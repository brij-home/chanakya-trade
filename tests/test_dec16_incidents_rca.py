"""
tests/test_dec16_incidents_rca.py
─────────────────────────────────
Holistic regression tests for all runtime & log incidents observed on 2026-12-16:
  1. SPREAD_ONLY vertical spreads must NOT fire single-leg DE_RISK_0_5R compression,
     and must remain spot-shielded against shallow single-leg micro-dips while spot
     holds structural anchor and drawdown stays below catastrophic ceiling.
  2. Tight-SL (<12% initial risk) options like INDEX_MICRO_SCALP must NOT fire
     DE_RISK_0_5R compressing stop to -3% noise; sub-entry DE_RISK_0_5R must stay
     spot-shielded on <4% dips above initial_stop_loss while spot holds.
  3. FreeIndexRouter must evaluate SPREAD_ONLY spreads by net defined risk
     (net_debit - spread_stop_loss), not gross Leg-1 SL distance, and throttle
     duplicate suppression warnings.
  4. Predator Index Directional Attempt Cap warning logs must be rate-limited per
     (index, direction) so scan loops don't flood telemetry/events.jsonl.
  5. UnifiedFlattradeRateGate.get_diagnostics() must handle max_per_min <= 0 without
     ZeroDivisionError.
  6. Flattrade WebSocket transient socket timeouts/resets (10060/10054) off-market
     must log at INFO rather than inflating WARNING incident counts.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from unittest.mock import patch

from config.constants import IST
from engine.alert_evaluator import (
    evaluate_alert_invalidation,
    evaluate_alert_targets_and_trailing,
)
from engine.alert_model import AutoAlert
from engine.free_index_router import FreeIndexRouter
from engine.pipeline.record_stages import (
    _should_log_predator_cap_warning,
    clear_predator_cap_warn_cache,
)
from engine.synthetic_sl import evaluate_synthetic_spot_sl
from market.flattrade_rate_gate import UnifiedFlattradeRateGate


def _future_exp(days: int = 7) -> str:
    return (datetime.now(IST) + timedelta(days=days)).strftime("%Y-%m-%d")


def test_dec16_spread_only_exempt_from_de_risk_and_spot_shielded() -> None:
    """SENSEX 84100/83600 PE SPREAD_ONLY must neither compress Leg-1 SL via DE_RISK_0_5R nor stop on micro-dip."""
    exp = _future_exp(1)
    hedge_plan = {
        "preferred_vehicle": "SPREAD_ONLY",
        "strategy": "BEAR_PUT_SPREAD",
        "buy_strike": 84100.0,
        "sell_strike": 83600.0,
        "strike_width": 500.0,
        "net_debit_per_share": 233.7,
        "spread_stop_loss": 116.85,
    }
    alert = AutoAlert(
        alert_id="aa-index-put-setup-sensex-pe-84100-0915-20261216",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="SENSEX",
        exchange="BFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="SENSEX 84100 PE",
        summary="Spread test",
        ltp=404.5,
        trigger_level=404.5,
        initial_entry_premium=404.5,
        option_premium=404.5,
        stop_loss=331.7,
        initial_stop_loss=331.7,
        target_level=550.1,
        strike=84100.0,
        option_type="PE",
        contract_symbol="BSE:SENSEX26D1784100PE",
        expiry_date=exp,
        underlying_spot=83982.38,
        structural_spot_sl=84116.8,
        preferred_vehicle="SPREAD_ONLY",
        is_live=True,
        actionable_plan={
            "preferred_vehicle": "SPREAD_ONLY",
            "hedge_plan": hedge_plan,
        },
        metrics={"hedge_plan": hedge_plan, "spot": 83982.38},
    )

    # At +0.55R on Leg 1 (404.5 + 0.55 * 72.8 = 444.54), SPREAD_ONLY must NOT compress Leg-1 SL
    res_trail = evaluate_alert_targets_and_trailing(alert, current_ltp=444.54)
    assert res_trail is None or res_trail.new_milestone != "DE_RISK_0_5R"

    # Even if nominal stop was previously compressed to 379.02, a micro-dip to 377.3 while spot
    # holds below 84116.8 must stay spot-shielded (not invalidated on Leg-1 tick).
    alert.stage = "DE_RISK_0_5R"
    alert.achieved_milestones = ["DE_RISK_0_5R"]
    alert.stop_loss = 379.02
    synth = evaluate_synthetic_spot_sl(
        alert, current_option_ltp=377.3, current_spot_override=83990.0
    )
    assert synth.is_invalidated is False
    assert synth.is_freak_wick_shielded is True

    with patch("market.quotes.get_ltp", return_value=83990.0):
        reason = evaluate_alert_invalidation(alert, current_ltp=377.3)
    assert reason is None


def test_dec16_micro_scalp_skips_tight_de_risk_and_compressed_sl_shield() -> None:
    """Tight-SL INDEX_MICRO_SCALP skips DE_RISK_0_5R; sub-entry DE_RISK_0_5R stays shielded on <4% dips above init SL."""
    exp = _future_exp(6)
    scalp = AutoAlert(
        alert_id="aa-index-micro-scalp-nifty-pe-25850-20261216",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="NIFTY 25850 PE",
        summary="Scalp",
        ltp=215.8,
        trigger_level=215.8,
        initial_entry_premium=215.8,
        option_premium=215.8,
        stop_loss=196.4,  # 9.0% initial risk (< 12%)
        initial_stop_loss=196.4,
        target_level=254.6,
        strike=25850.0,
        option_type="PE",
        contract_symbol="NSE:NIFTY26D2225850PE",
        expiry_date=exp,
        underlying_spot=25810.0,
        structural_spot_sl=25865.0,
        is_live=True,
    )
    res_scalp = evaluate_alert_targets_and_trailing(scalp, current_ltp=226.5)  # +0.55R
    assert res_scalp is None or res_scalp.new_milestone != "DE_RISK_0_5R"

    # SMT_SWEEP PE pattern: entry=186.7, init_sl=153.9 (17.6% risk), compressed stop=175.22.
    # Shallow dip to 173.6 (-0.9% below compressed SL, well above 153.9) while spot holds stays shielded.
    smt = AutoAlert(
        alert_id="aa-smt-sweep-nifty-pe-20261216",
        alert_type="SMT_SWEEP",
        stage="DE_RISK_0_5R",
        achieved_milestones=["DE_RISK_0_5R"],
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="NIFTY 25850 PE",
        summary="SMT",
        ltp=173.6,
        trigger_level=186.7,
        initial_entry_premium=186.7,
        option_premium=186.7,
        stop_loss=175.22,
        initial_stop_loss=153.9,
        target_level=252.3,
        strike=25850.0,
        option_type="PE",
        contract_symbol="NSE:NIFTY26D2225850PE",
        expiry_date=exp,
        underlying_spot=25810.0,
        structural_spot_sl=25880.0,
        is_live=True,
    )
    synth_shallow = evaluate_synthetic_spot_sl(
        smt, current_option_ltp=173.6, current_spot_override=25815.0
    )
    assert synth_shallow.is_invalidated is False
    assert synth_shallow.is_freak_wick_shielded is True

    # Deep collapse past initial_stop_loss (152.0 < 153.9) disables shallow shielding
    synth_deep = evaluate_synthetic_spot_sl(
        smt, current_option_ltp=152.0, current_spot_override=25815.0
    )
    assert synth_deep.is_freak_wick_shielded is False


def test_dec16_free_index_router_spread_only_and_log_throttle(monkeypatch, caplog) -> None:
    """FreeIndexRouter accepts valid SPREAD_ONLY defined-risk alerts and throttles repeat suppression warnings."""
    monkeypatch.setenv("TELEGRAM_FREE_INDEX_CHAT_ID", "-1004298387260")
    monkeypatch.setenv("TELEGRAM_FREE_INDEX_ENABLED", "1")
    router = FreeIndexRouter()

    nifty_spread = AutoAlert(
        alert_id="aa-index-call-setup-nifty-ce-25750-0915-20261216",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY 25750 CE",
        summary="Bear Trap",
        ltp=255.3,
        trigger_level=255.3,
        stop_loss=202.4,  # Gross Leg-1 SL is 52.9 pts (> 35 naked cap)
        target_level=361.1,
        strike=25750.0,
        option_type="CE",
        contract_symbol="NSE:NIFTY26D2225750CE",
        underlying_spot=25842.65,
        structural_spot_sl=25754.6,
        preferred_vehicle="SPREAD_ONLY",
        actionable_plan={
            "preferred_vehicle": "SPREAD_ONLY",
            "hedge_plan": {
                "preferred_vehicle": "SPREAD_ONLY",
                "net_debit_per_share": 145.65,
                "spread_stop_loss": 72.83,  # Net risk 72.82 pts <= 32% of 255.3 (81.7)
            },
        },
    )
    assert router.is_candidate(nifty_spread) is True

    sensex_spread = AutoAlert(
        alert_id="aa-index-put-setup-sensex-pe-83900-0915-20261216",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="SENSEX",
        exchange="BFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="SENSEX 83900 PE",
        summary="Spread",
        ltp=372.25,
        trigger_level=372.25,
        stop_loss=252.3,  # Gross Leg-1 SL 119.9 pts (> 111.7 naked cap)
        target_level=612.15,
        strike=83900.0,
        option_type="PE",
        contract_symbol="BSE:SENSEX26D1783900PE",
        underlying_spot=83980.0,
        structural_spot_sl=84100.0,
        preferred_vehicle="SPREAD_ONLY",
        actionable_plan={
            "preferred_vehicle": "SPREAD_ONLY",
            "hedge_plan": {
                "preferred_vehicle": "SPREAD_ONLY",
                "net_debit_per_share": 243.5,
                "spread_stop_loss": 121.75,  # Net risk 121.75 <= 35% of 372.25 (130.3)
            },
        },
    )
    assert router.is_candidate(sensex_spread) is True

    # Naked NIFTY wide option (>35 pts) still suppressed, and duplicate suppression only warns once
    naked_wide = AutoAlert(
        alert_id="aa-options-momentum-nifty-ce-25750-20261216",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY 25750 CE",
        summary="Naked wide SL",
        ltp=255.3,
        trigger_level=255.3,
        stop_loss=202.4,
        target_level=361.1,
        strike=25750.0,
        option_type="CE",
        contract_symbol="NSE:NIFTY26D2225750CE",
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="engine.free_index_router"):
        assert router.is_candidate(naked_wide) is False
        assert router.is_candidate(naked_wide) is False
    warn_msgs = [
        r
        for r in caplog.records
        if r.name == "engine.free_index_router" and r.levelno == logging.WARNING
    ]
    assert len(warn_msgs) == 1


def test_dec16_predator_cap_warning_throttled() -> None:
    """Predator Index Directional Attempt Cap warning fires once per cooldown per (index, direction)."""
    clear_predator_cap_warn_cache()
    assert _should_log_predator_cap_warning("NIFTY", "BEARISH", cooldown_sec=600.0) is True
    assert _should_log_predator_cap_warning("NIFTY", "BEARISH", cooldown_sec=600.0) is False
    assert _should_log_predator_cap_warning("SENSEX", "BEARISH", cooldown_sec=600.0) is True
    assert _should_log_predator_cap_warning("NIFTY", "BULLISH", cooldown_sec=600.0) is True
    clear_predator_cap_warn_cache()


def test_dec16_flattrade_rate_gate_diagnostics_zero_max_per_min() -> None:
    """UnifiedFlattradeRateGate.get_diagnostics() must not raise ZeroDivisionError when max_per_min == 0."""
    gate = UnifiedFlattradeRateGate(max_per_sec=1.0, max_per_min=0.0, max_hist_per_sec=1.0)
    diag = gate.get_diagnostics()
    assert diag["utilization_pct"] == 0.0
    assert diag["max_per_min"] == 0.0


def test_dec16_flattrade_off_market_ws_notice_logs_info(caplog) -> None:
    """Transient Flattrade WS timeouts/resets (10060/10054) off-market must log INFO, never WARNING."""
    from brokers.flattrade import _log_flattrade_ws_notice

    with (
        patch("market.calendar.is_market_open", return_value=False),
        caplog.at_level(logging.INFO, logger="brokers.flattrade"),
    ):
        _log_flattrade_ws_notice(TimeoutError("[WinError 10060] A connection attempt failed"))
        _log_flattrade_ws_notice(
            ConnectionResetError("[WinError 10054] Connection forcibly closed")
        )

    assert not any(r.levelno >= logging.WARNING for r in caplog.records)
    assert len([r for r in caplog.records if r.levelno == logging.INFO]) == 2


def test_dec16_render_auto_alert_default_in_market_respects_live_hours() -> None:
    """render_auto_alert(alert) with in_market=None must resolve live market hours dynamically, never default to OFF-MARKET."""
    from bot.alert_templates import render_auto_alert

    alert = AutoAlert(
        alert_id="aa-index-micro-scalp-nifty-pe-25850-inmarket-20261216",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="NIFTY 25850 PE 1m Micro Breakout",
        summary="NIFTY 25850 PE micro breakout ignited at ₹215.8.",
        ltp=215.85,
        trigger_level=215.8,
        stop_loss=196.4,
        target_level=254.6,
        strike=25850.0,
        option_type="PE",
        contract_symbol="NSE:NIFTY26D2225850PE",
        underlying_spot=25751.35,
        structural_spot_sl=25797.7,
        time_horizon="SCALP",
        is_live=True,
        environment="LIVE",
    )

    with patch("engine.alerts._is_market_hours", return_value=True):
        live_html = render_auto_alert(alert)
    assert "[LIVE]" in live_html
    assert "[OFF-MARKET]" not in live_html
    assert "NEW EOD WATCHLIST" not in live_html
    assert "Market is closed" not in live_html

    with patch("engine.alerts._is_market_hours", return_value=False):
        eod_html = render_auto_alert(alert)
    assert "[OFF-MARKET]" in eod_html
    assert "Market is closed" in eod_html


def test_dec16_debit_spread_avoids_atm_zero_runway_short_wing_on_6dte(monkeypatch) -> None:
    """_select_debit_spread_short_wing must not short ATM 25750 PE when spot is 25751.35 on 6 DTE."""
    from engine.defined_risk_spreads import _select_debit_spread_short_wing

    monkeypatch.setattr("engine.defined_risk_spreads._lookup_chain_premium", lambda *a, **kw: None)
    sell_strike, sell_prem = _select_debit_spread_short_wing(
        sym="NIFTY",
        spot=25751.35,
        dte=6,
        eff_iv=0.14,
        option_type="PE",
        buy_strike=25850.0,
        buy_prem=215.85,
        step=50.0,
    )
    width = 25850.0 - sell_strike
    net_debit = 215.85 - sell_prem
    rr = (width - net_debit) / max(0.01, net_debit)
    assert sell_strike <= 25700.0
    assert (25751.35 - sell_strike) >= 50.0
    assert rr >= 1.0


def test_dec16_nifty_25850_pe_micro_scalp_poor_spread_demoted_cleanly() -> None:
    """Poor 1:0.9, -0.09 delta, zero-runway SCALP spread must demote SPREAD_ONLY and strip spread mandate badges."""
    from bot.alert_templates import render_auto_alert
    from engine.alert_view_models.hedge_plan_vm import _resolve_renderable_hedge_plan

    bad_spread = {
        "strategy_name": "BEAR_PUT_SPREAD",
        "underlying": "NIFTY",
        "spot_price": 25751.35,
        "lot_size": 65,
        "net_debit_per_unit": 52.95,
        "max_loss": 3441.75,
        "max_profit": 3058.25,
        "risk_reward_ratio": 0.89,
        "sentiment": "BEARISH",
        "legs": [
            {
                "symbol": "NSE:NIFTY26D2225850PE",
                "option_type": "PE",
                "strike": 25850.0,
                "side": "BUY",
                "premium": 215.85,
                "quantity": 65,
                "dte": 6,
                "expiry": _future_exp(6),
            },
            {
                "symbol": "NSE:NIFTY26D2225750PE",
                "option_type": "PE",
                "strike": 25750.0,
                "side": "SELL",
                "premium": 162.9,
                "quantity": 65,
                "dte": 6,
                "expiry": _future_exp(6),
            },
        ],
    }
    alert = AutoAlert(
        alert_id="aa-index-micro-scalp-nifty-pe-25850-20261216",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="NIFTY 25850 PE 1m Micro Breakout",
        summary="NIFTY 25850 PE micro breakout ignited at ₹215.8.",
        ltp=215.85,
        trigger_level=215.8,
        stop_loss=196.4,
        target_level=254.6,
        strike=25850.0,
        option_type="PE",
        contract_symbol="NSE:NIFTY26D2225850PE",
        expiry_date=_future_exp(6),
        underlying_spot=25751.35,
        structural_spot_sl=25797.7,
        time_horizon="SCALP",
        lot_size=65,
        is_live=True,
        environment="LIVE",
        actionable_plan={
            "action": "BUY",
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "hedged_spread": bad_spread,
        },
        metrics={
            "conviction_tier": "DEFINED_RISK_ONLY",
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "hedged_spread": bad_spread,
        },
    )

    hp = _resolve_renderable_hedge_plan(alert.actionable_plan, alert)
    assert isinstance(hp, dict)
    assert hp["is_poor_rr"] is True
    assert hp["preferred_vehicle"] != "SPREAD_ONLY"

    with patch("engine.alerts._is_market_hours", return_value=True):
        html = render_auto_alert(alert)
    assert "[LIVE]" in html
    assert "[OFF-MARKET]" not in html
    assert "HEDGED SPREAD MANDATED" not in html
    assert "DO NOT BUY NAKED" not in html
    assert "[🛡️ SPREAD]" not in html
