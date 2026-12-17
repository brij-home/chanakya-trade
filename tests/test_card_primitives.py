"""Unit tests for shared card primitives and compact trader-first SPREAD_ONLY layout."""

from __future__ import annotations

from types import SimpleNamespace

from bot.alert_templates import render_auto_alert
from bot.cards.primitives import (
    compute_rr_from_levels,
    dedupe_headline_option_verb,
    dedupe_option_action_and_contract,
    format_compact_cpr_line,
    format_compact_targets_line,
    format_no_chase_and_discipline,
    normalize_signal_tags,
    parse_numeric_price,
)


def test_parse_numeric_price_handles_currencies_and_invalid():
    assert parse_numeric_price("₹25,842.65") == 25842.65
    assert parse_numeric_price("$84,893.89") == 84893.89
    assert parse_numeric_price(145.7) == 145.7
    assert parse_numeric_price(None, default=1.5) == 1.5
    assert parse_numeric_price(True, default=-1.0) == -1.0
    assert parse_numeric_price("N/A", default=0.0) == 0.0


def test_dedupe_option_action_and_headline_verb():
    assert dedupe_option_action_and_contract("BUY CE", "NIFTY 25750 CE") == "BUY"
    assert dedupe_option_action_and_contract("BUY NIFTY 24500 CE", "NIFTY 24500 CE") == (
        "BUY NIFTY 24500 CE"
    )
    assert dedupe_option_action_and_contract("EXECUTE HEDGED SPREAD", "SENSEX 84100 PE") == (
        "EXECUTE HEDGED SPREAD"
    )
    assert dedupe_option_action_and_contract("BUY BULL CALL SPREAD", "NIFTY SPREAD") == "BUY"

    # Headline verb dedupe must preserve option contract token while stripping redundant BUY/SELL tag
    assert dedupe_headline_option_verb("CONCOR 485 PE · BUY_PE") == "CONCOR 485 PE"
    assert dedupe_headline_option_verb("M&M 2950 PE · (Vol/OI 3.22x)") == (
        "M&M 2950 PE · (Vol/OI 3.22x)"
    )


def test_compute_rr_from_levels_is_honest_with_no_fabrication():
    assert compute_rr_from_levels(100.0, 80.0, 160.0) == "1:3.0"
    assert compute_rr_from_levels(None, 80.0, 160.0) is None
    assert compute_rr_from_levels(100.0, 100.0, 160.0) is None
    assert compute_rr_from_levels(100.0, 80.0, None) is None


def test_format_no_chase_and_discipline_dedupes_redundant_wait_rule():
    alert = SimpleNamespace(symbol="SENSEX")
    plan = {
        "no_chase_boundary": 252.4,
        "when_to_wait": "DO NOT CHASE above ₹252.4. Wait for spread pullback into ₹233.7 zone.",
    }
    nc_inline, wait_str, nc_num = format_no_chase_and_discipline(
        alert, plan, "EXECUTE HEDGED SPREAD", 233.7, currency="₹", decimals=1, is_option_plan=True
    )
    assert nc_num == 252.4
    assert "No-Chase:" in nc_inline
    assert "above ₹252.4" in nc_inline
    assert "Discipline:" in wait_str
    assert "DO NOT CHASE" not in wait_str.upper()

    # Spot-scale no-chase on option plan auto-rescues into option-scale (+5%)
    spot_plan = {"no_chase_boundary": 26100.0}
    nc_spot, _, nc_spot_num = format_no_chase_and_discipline(
        alert, spot_plan, "BUY", 240.0, currency="₹", decimals=1, is_option_plan=True
    )
    assert nc_spot_num == 252.0
    assert "above ₹252.0" in nc_spot


def test_format_compact_targets_line_dedupes_and_formats_labels():
    line = format_compact_targets_line("₹118.00", "₹145.00", "₹172.00")
    assert line == (
        "• <b>T1:</b> <code>₹118.00</code> | <b>T2:</b> <code>₹145.00</code> | <b>T3 (Runner):</b> <code>₹172.00</code>"
    )
    # Duplicate T2 omitted automatically
    deduped = format_compact_targets_line("₹118.00", "₹118.00", None)
    assert deduped == "• <b>T1:</b> <code>₹118.00</code>"


def test_format_compact_cpr_line_calibrated_narrow_and_stale_rejection():
    # SENSEX narrow threshold is 0.08%: 0.06% is NARROW, while 0.10% is calibrated AVERAGE
    cpr_narrow = {"pivot": 84805.5, "bc": 84780.0, "tc": 84831.0, "width_pct": 0.06}
    line_narrow = format_compact_cpr_line(cpr_narrow, spot_px=83982.38, symbol="SENSEX")
    assert "NARROW (0.06%)" in line_narrow
    assert "84,805.5" in line_narrow
    assert "Trend Expansion" in line_narrow
    assert "Below CPR" in line_narrow

    cpr_avg = {"pivot": 84805.5, "bc": 84764.4, "tc": 84846.7, "width_pct": 0.10}
    line_avg = format_compact_cpr_line(cpr_avg, spot_px=83982.38, symbol="SENSEX")
    assert "0.10%" in line_avg
    assert "NARROW" not in line_avg

    # >5% stale CPR rejected cleanly
    assert format_compact_cpr_line(cpr_avg, spot_px=75000.0, symbol="SENSEX") == ""


def test_normalize_signal_tags_shortens_and_caps():
    tags = normalize_signal_tags(
        [
            "Call Writing Ceiling",
            "Camarilla L5 Expansion",
            "Trend Pullback Rejection",
            "Failed Day High Breakout",
            "Day Low Breakdown",
            "Triple-DMI: Triple Bearish Confirmed",
        ],
        max_items=5,
    )
    assert len(tags) == 5
    assert tags == [
        "Call Ceiling",
        "Cam L5",
        "Pullback Rej",
        "Day High Trap",
        "Day Low Break",
    ]


def test_sensex_spread_only_card_compactness_and_trader_clarity():
    """Verify SENSEX SPREAD_ONLY card surfaces spread legs compactly with zero redundancy."""
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="aa-index-put-sensex-20261216",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="SENSEX",
        exchange="BFO",
        segment="FNO",
        direction="BEARISH",
        headline="SENSEX 84100 PE FAILED DAY HIGH BREAKOUT (BULL TRAP) · V/OI 29.5x",
        summary="Bull Trap above Day High (₹83,982.4, pierce 0.08%, wick 72%)",
        ltp=83982.38,
        underlying_spot=83982.38,
        strike=84100.0,
        option_type="PE",
        option_premium=404.50,
        contract_symbol="BSE:SENSEX26D1784100PE",
        expiry_date="2026-12-17",
        lot_size=20,
        stop_loss=84116.8,
        target_level=83600.0,
        confidence=96,
        trigger_level=233.7,
        actionable_plan={
            "action": "EXECUTE HEDGED SPREAD",
            "contract": "BSE:SENSEX26D1784100PE",
            "preferred_vehicle": "SPREAD_ONLY",
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "entry_range": "₹233.7",
            "stop_loss": "₹116.8",
            "target": "₹420.1",
            "dte": 1,
            "spot_stop_loss": 84116.8,
            "no_chase_boundary": 252.4,
            "iv_skew": {"status": "ACTIVE", "regime": "BALANCED_SYMMETRIC", "atm_skew": 0.0},
            "hedge_plan": {
                "strategy": "BEAR_PUT_SPREAD",
                "sentiment": "BEARISH",
                "preferred_vehicle": "SPREAD_ONLY",
                "mandate_reason": "Positive Gamma Pin Defense",
                "buy_leg": "BUY SENSEX 84100 PE @ ₹404.5",
                "sell_leg": "SELL SENSEX 83600 PE @ ₹170.8",
                "net_debit_per_share": 233.7,
                "max_loss": 4674,
                "max_profit": 5326,
                "booking_target_70": 420.1,
                "spread_stop_loss": 116.8,
                "risk_reward": "1:1.1",
                "net_delta": -0.24,
                "long_delta": -0.54,
                "short_delta": -0.30,
                "dte": 1,
                "short_strike": 83600,
                "adaptive_regime": "WIDE STRUCTURE SPREAD (500 pt width)",
                "legs": [{"strike": 84100, "side": "BUY"}, {"strike": 83600, "side": "SELL"}],
            },
        },
        metrics={
            "cpr": {"pivot": 84805.5, "bc": 84764.4, "tc": 84846.7, "width_pct": 0.10},
            "gex": {
                "call_wall": 84000,
                "put_wall": 84000,
                "flip_strike": 84800,
                "gamma_regime": "NEGATIVE_GAMMA_ACCELERATION",
            },
            "signals": [
                "Call Writing Ceiling",
                "Camarilla L5 Expansion",
                "Trend Pullback Rejection",
                "Failed Day High Breakout",
                "Day Low Breakdown",
            ],
        },
    )

    msg = render_auto_alert(alert, in_market=True)
    top_fold = msg.split("<blockquote expandable>")[0].strip().splitlines()
    assert len(top_fold) <= 13, f"Top fold too tall ({len(top_fold)} lines):\n" + "\n".join(
        top_fold
    )
    assert msg.count("DO NOT BUY NAKED") == 1
    assert "CHOP / RANGE DEFENSE" not in msg
    assert "84,805.5, 0.10%" in msg
    assert "BUY SENSEX 84100 PE" in msg
    assert "SELL SENSEX 83600 PE" in msg
    assert "Expiry:" in msg
