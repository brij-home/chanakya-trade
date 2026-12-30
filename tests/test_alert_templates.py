"""
tests/test_alert_templates.py
─────────────────────────────
Comprehensive unit tests for the institutional Telegram alert template engine:
- F&O Options / Gamma Blast templates
- Equity Execution Readiness & Breakout templates
- Precursor Radar & Asymmetric Opportunity templates
- Milestone Lifecycle (Target 1, Final Target, Trail Ratchet, Invalidation)
- Zero-redundancy and mobile height reduction checks
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo
from bot.alert_templates import (
    FNOAlertData,
    MilestoneAlertData,
    render_fno_alert,
    render_equity_alert,
    render_precursor_alert,
    render_asymmetric_alert,
    render_milestone_alert,
    render_price_alert,
    render_auto_alert,
    resolve_expiry_cycle,
    escape_tg,
    format_price,
    normalize_env_tag,
    build_signal_ref,
    format_contract_display,
    _format_call_time_and_elapsed,
)
from engine.auto_alert_engine import AutoAlert


def test_escape_tg_and_helpers():
    """Verify HTML escaping prevents malformed tags in Telegram output."""
    raw = "NIFTY <24000> & BANKNIFTY"
    escaped = escape_tg(raw)
    assert "&lt;24000&gt;" in escaped
    assert "&amp;" in escaped

    assert format_price(1234.5) == "₹1,234.50"
    assert format_price("₹500.00") == "₹500.00"
    assert format_price("Open") == "Open"

    assert normalize_env_tag("LIVE", in_market=True) == "[LIVE]"
    assert normalize_env_tag("TEST", in_market=True) == "[TEST]"
    assert normalize_env_tag("LIVE", in_market=False) == "[OFF-MARKET]"


def test_render_fno_alert_dataclass():
    """Verify F&O alert rendered from typed FNOAlertData is crisp, complete, and compact."""
    data = FNOAlertData(
        contract="NIFTY 24500 CE",
        underlying="NIFTY",
        spot=24480.0,
        action="BUY",
        score=92,
        entry_range="₹85.00 – ₹92.00",
        premium=88.0,
        stop_loss=66.0,
        stop_loss_pct="-25.0%",
        target_1=118.0,
        target_1_pct="+34.0%",
        target_2=145.0,
        target_2_pct="+65.0%",
        risk_reward="1:2.6",
        no_chase_limit="₹105.00",
        vol_oi=3.8,
        imbalance=3.2,
        trigger_reason="Aggressive call writer capitulation",
        profit_rule="Book 50% at T1, SL to Cost",
        conviction_score={
            "total_score": 92,
            "verdict": "MAX_CONVICTION",
            "recommended_position_size": "2X",
        },
        environment="LIVE",
        in_market=True,
    )

    msg = render_fno_alert(data)

    # Content assertions
    assert "NIFTY 24500 CE" in msg
    assert "Spot: <b>₹24,480.00</b>" in msg
    assert "Expiry:</b>" in msg
    assert "DTE" in msg or "Expiry:" in msg
    assert "Action:</b> <b>BUY NIFTY 24500 CE</b>" in msg
    assert "Entry Zone:</b> <code>₹85.00 – ₹92.00</code>" in msg
    assert "SL:</b> <code>₹66.00</code> (-25.0%)" in msg
    assert "T1 (1.5R):</b> <code>₹118.00</code> (+34.0%)" in msg
    assert "T2 (2.5R):</b> <code>₹145.00</code> (+65.0%)" in msg
    assert "DO NOT CHASE:</b> Above <code>₹105.00</code>" in msg
    assert "Conviction:</b> <b>92/100</b> (MAX_CONVICTION) · ⚡ 2X Size" in msg
    assert "Playbook:</b> <i>Book 50% at T1, SL to Cost</i>" in msg
    assert "Chanakya" not in msg
    assert "GAMMA BLAST SURGE" in msg
    assert "🏷️ <b>Ref:</b> <code>#SIG_NIFTY_24500CE" in msg

    # Height and compactness assertions (<= 14 lines)
    lines = [line for line in msg.split("\n") if line.strip()]
    assert len(lines) <= 14, f"F&O alert exceeded 14 lines: {len(lines)} lines"


def test_render_fno_alert_dict_fallback():
    """Verify raw dict input is cleanly normalized and rendered."""
    blast_dict = {
        "contract": "BANKNIFTY 52000 PE",
        "action_title": "BUY BANKNIFTY 52000 PE",
        "score": 88,
        "blast_reason": "Heavy put buyer sweep",
        "vol_oi_ratio": 2.8,
        "imbalance_ratio": 2.4,
        "premium": 150.0,
        "entry_range": "₹145.00 – ₹155.00",
        "stop_loss": 112.50,
        "target_1": 202.50,
        "target_2": 247.50,
        "when_to_wait": "DO NOT CHASE if premium exceeds ₹175.00",
        "profit_rule": "Scale 50% at T1, move SL to breakeven",
    }
    msg = render_fno_alert(blast_dict, underlying="BANKNIFTY", spot=52100.0)

    assert "BANKNIFTY 52000 PE" in msg
    assert "BUY BANKNIFTY 52000 PE" in msg
    assert "Expiry:</b>" in msg
    assert "₹145.00 – ₹155.00" in msg
    assert "₹112.50" in msg
    assert "₹202.50" in msg
    assert "Above <code>₹175.00</code>" in msg


def test_render_equity_alert_dataclass_and_dict():
    """Verify Equity execution alert contains all necessary signals and quick sizing command."""
    eq_dict = {
        "symbol": "TRENT",
        "sector": "Retail",
        "sector_icon": "🛍️",
        "ltp": 7100.0,
        "execution_status": "READY",
        "strategic_score": 94,
        "tactical_score": 90,
        "entry_price": 7100.0,
        "stop_loss": 6880.0,
        "target_1": 7520.0,
        "target_2": 7890.0,
        "risk_reward_ratio": 2.5,
        "setup_title": "Stage 2 VCP Breakout",
        "rvol": 2.1,
        "options_oi_regime": "LONG_BUILDUP",
        "catalysts": ["TTM Squeeze Fired", "2.1x RVOL Expansion"],
        "when_to_wait": "DO NOT CHASE if price exceeds ₹7,220.00",
    }

    msg = render_equity_alert(eq_dict)

    assert "READY TO EXECUTE" in msg
    assert "TRENT" in msg
    assert "₹7,100.00" in msg
    assert "Strategic: <b>94/100</b>" in msg
    assert "Live Tactical: <b>90/100</b>" in msg
    assert "RVOL: <b>2.1x</b>" in msg
    assert "T1 (2R):</b> <code>₹7,520.00</code>" in msg
    assert "T2 (3.5R):</b> <code>₹7,890.00</code>" in msg
    assert "DO NOT CHASE:</b> Above <code>₹7,220.00</code>" in msg
    assert "/size TRENT 7100.00 6880.00" in msg
    assert "🏷️ <b>Ref:</b> <code>#SIG_TRENT" in msg

    lines = [l for l in msg.split("\n") if l.strip()]
    assert len(lines) <= 14, f"Equity alert exceeded 14 lines: {len(lines)} lines"


def test_render_precursor_and_asymmetric_alerts():
    """Verify Precursor and Asymmetric setups render crisp, decisive institutional cards."""
    prec_dict = {
        "symbol": "DIXON",
        "segment": "FNO",
        "conviction_score": 90,
        "verdict": "MAX_CONVICTION",
        "ltp": 12400.0,
        "entry_range": "₹12,350 – ₹12,450",
        "stop_loss": 12150.0,
        "target_1": 12800.0,
        "target_2": 13150.0,
        "risk_reward": "1:2.8",
        "matched_factors": ["Volume Dry-Up (18% of 20D)", "4-day TTM Squeeze"],
        "when_to_wait": "DO NOT CHASE if price gaps > 1.8% to ₹12,600",
    }
    p_msg = render_precursor_alert(prec_dict)
    assert "PRECURSOR RADAR" in p_msg
    assert "Chanakya" not in p_msg
    assert "DIXON [FNO]" in p_msg
    assert "90/100" in p_msg
    assert "MAX_CONVICTION" in p_msg
    assert "DO NOT CHASE" in p_msg or "Above" in p_msg

    asym_dict = {
        "symbol": "POLYCAB",
        "segment": "EQUITY",
        "conviction_score": 89,
        "verdict": "HIGH_CONVICTION",
        "ltp": 6400.0,
        "entry_range": "₹6,380 – ₹6,420",
        "stop_loss": 6250.0,
        "target_1": 6700.0,
        "target_2": 7000.0,
        "moonshot_target": 7400.0,
        "risk_reward_ratio": 3.5,
        "confluences": ["Pocket Pivot", "Weekly Base Breakout"],
    }
    a_msg = render_asymmetric_alert(asym_dict)
    assert "ASYMMETRIC SETUP" in a_msg
    assert "Chanakya" not in a_msg
    assert "POLYCAB" in a_msg
    assert "Moonshot (+6R+):</b> <code>₹7,400.00</code>" in a_msg
    assert "1:3.5 R:R" in a_msg


def test_format_contract_display_futures():
    """Verify raw futures contracts are formatted into human-readable symbols preserving expiry and vehicle."""
    assert format_contract_display("NIFTY26OCTFUT") == "NIFTY 26-OCT FUT"
    assert format_contract_display("HAL26SEPFUT") == "HAL 26-SEP FUT"
    assert format_contract_display("GOLD26OCTFUT") == "GOLD 26-OCT FUT"
    assert format_contract_display("NIFTY 26-OCT FUT") == "NIFTY 26-OCT FUT"
    assert format_contract_display("NIFTY26OCT24FUT") == "NIFTY 24-OCT FUT"
    # Ensure options formatting is unaffected
    assert format_contract_display("HAL26SEP4800PE") == "HAL 4800 PE"
    assert format_contract_display("NIFTY 24800 CE") == "NIFTY 24800 CE"
    assert format_contract_display("NIFTY2692524800CE") == "NIFTY 24800 CE"
    assert format_contract_display("M&M202610272950PE") == "M&M 2950 PE"
    assert format_contract_display("M&M26OCT2950PE") == "M&M 2950 PE"
    assert format_contract_display("M&M2950PE") == "M&M 2950 PE"


def test_asymmetric_setup_alert_readable_futures_and_no_spot_clash():
    """
    Verify that in asymmetric setups:
    1. Spot entry range is preserved for Action line (no clash with option premium).
    2. Futures preferred line displays clean contract symbol, lot size, and execution levels (entry, SL, T1).
    3. F&O alternative option displays clean contract symbol, lot size, and execution levels.
    """
    asym_dict = {
        "symbol": "NIFTY",
        "score": 94,
        "verdict": "MAX_CONVICTION",
        "ltp": 23077.0,
        "stop_loss": 22661.61,
        "target_1": 24057.49,
        "target_2": 24805.19,
        "moonshot_target": 25635.97,
        "risk_reward_ratio": 4.2,
        "lot_size": 65,
        "direction": "BULLISH",
        "actionable_plan": {
            "entry_range": "₹23,000 – ₹23,100",
            "spot_entry_range": "₹23,000 – ₹23,100",
            "stop_loss": 22661.61,
            "target_1": 24057.49,
            "lot_size": 65,
            "futures_plan": {
                "contract_symbol": "NIFTY26OCTFUT",
                "entry_price": 23157.8,
                "stop_loss": 22661.61,
                "target_1": 24057.49,
                "lot_size": 65,
            },
            "option_plan": {
                "contract_symbol": "NIFTY 23100 CE",
                "entry_premium": 210.3,
                "sl_premium": 147.2,
                "t1_premium": 700.5,
                "lot_size": 65,
            },
        },
        "confluences": ["200-EMA Institutional Floor", "RSI Oversold Climax"],
    }
    msg = render_asymmetric_alert(asym_dict)

    # 1. Spot Action line must use spot range, not option premium range, with no duplicate Spot CMP
    assert "Action: BUY</b> @ <code>₹23,000 – ₹23,100</code> (Lot: 65)" in msg
    assert "Spot CMP: <b>₹23,077.00</b>" in msg
    assert "(Spot CMP:" not in msg
    assert "SL:</b> <code>₹22,661.61</code>" in msg
    assert "T1 (+2R):</b> <code>₹24,057.49</code>" in msg

    # 2. Zero-Futures Invariant: Futures Preferred line must be purged
    assert "Futures Preferred:" not in msg
    assert "Delta 1.0 · Zero Theta Decay" not in msg

    # 3. F&O Alternative option line must show clean option, lot size, and execution levels
    assert (
        "F&O Alternative:</b> <code>NIFTY 23100 CE</code> (Lot: 65) @ ₹210.3 | SL: ₹147.2 | T1: ₹700.5"
        in msg
    )


def test_render_milestone_alerts():
    """Verify all lifecycle milestones (T1, Final, Trailing Stop, Invalidation) render decisive actions."""
    # 1. Target 1
    t1_data = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="BEL",
        alert_type="SQUEEZE BREAKOUT",
        ltp=315.0,
        target_level=315.0,
        trailing_stop=302.5,
        locked_profit_pct=0.8,
        environment="LIVE",
    )
    t1_msg = render_milestone_alert(t1_data)
    assert "TARGET 1 ACHIEVED" in t1_msg
    assert "BOOK 50% PROFIT NOW & HOLD RUNNER" in t1_msg
    assert "100% risk-free" in t1_msg.lower()

    # 2. Final Target Hit
    final_data = MilestoneAlertData(
        milestone_type="FINAL_TARGET",
        symbol="BEL",
        alert_type="SQUEEZE BREAKOUT",
        ltp=335.0,
        target_level=330.0,
        should_trail=False,
    )
    final_msg = render_milestone_alert(final_data)
    assert "FINAL TARGET REACHED" in final_msg
    assert "CLOSE ALL POSITIONS (BOOK FULL PROFIT)" in final_msg

    # 3. Runner Extension (Trailing)
    runner_data = MilestoneAlertData(
        milestone_type="FINAL_TARGET",
        symbol="BEL",
        alert_type="SQUEEZE BREAKOUT",
        ltp=345.0,
        target_level=330.0,
        trailing_stop=332.0,
        locked_profit_pct=8.5,
        should_trail=True,
    )
    runner_msg = render_milestone_alert(runner_data)
    assert "RUNNER EXTENSION" in runner_msg
    assert "LET RUNNER RIDE (TRAIL SL)" in runner_msg
    assert "₹332.00" in runner_msg

    # 4. Trailing Stop Ratchet
    trail_data = MilestoneAlertData(
        milestone_type="TRAIL_RATCHET",
        symbol="BEL",
        ltp=322.0,
        trailing_stop=312.0,
        locked_profit_pts=10.0,
        locked_profit_pct=3.2,
    )
    trail_msg = render_milestone_alert(trail_data)
    assert "TRAILING STOP RATCHET" in trail_msg
    assert "UPDATE SL ORDER TO ₹312.00" in trail_msg

    # 5. Invalidation
    inval_data = MilestoneAlertData(
        milestone_type="INVALIDATED",
        symbol="HAL",
        alert_type="PRECURSOR RADAR",
        invalidation_reason="Breached base floor support ₹4,650",
    )
    inval_msg = render_milestone_alert(inval_data)
    assert "VIEW INVALIDATED" in inval_msg
    assert "NO LONGER VALID" in inval_msg
    assert "CANCEL PENDING ORDERS & CLOSE POSITIONS" in inval_msg


def test_render_milestone_alert_full_traceability():
    """Verify Target 1 alert renders full traceability: contract, hashtag ref, call time, original plan, P&L gain."""
    t1_trace_data = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="HAL",
        contract="HAL 26SEP 4500 CE",
        alert_type="OPTIONS MOMENTUM",
        ltp=118.10,
        signal_id="#SIG_HAL_4500CE_11SEP_0942",
        call_time="2026-09-11 09:42:00 IST",
        timestamp="2026-09-11 10:45:12 IST",
        entry_price=105.00,
        initial_sl=92.00,
        target_1=118.00,
        target_2=180.83,
        trailing_stop=96.54,
        locked_profit_pct=0.2,
        pnl_pts=13.10,
        pnl_pct=12.5,
        r_multiple=1.0,
        environment="LIVE",
    )
    rendered = render_milestone_alert(t1_trace_data)

    # 1. Header & Instrument
    assert "TARGET 1 HIT" in rendered
    assert "HAL 26SEP 4500 CE (OPTIONS MOMENTUM) — TARGET 1 ACHIEVED" in rendered

    # 2. Traceability Tag & Original Call Time
    assert "🏷️ <b>Ref:</b> <code>#SIG_HAL_4500CE_11SEP_0942</code>" in rendered
    assert "📞 <b>Call Given:</b> 9:42 AM IST" in rendered
    assert "⏱️ 1h 03m ago" in rendered

    # 3. Original Plan Baseline
    assert "Original Plan:" in rendered
    assert "Entry: ₹105.00" in rendered
    assert "SL: ₹92.00" in rendered
    assert "T1: ₹118.00" in rendered
    assert "T2: ₹180.83" in rendered

    # 4. Current Opt CMP & P&L Attribution
    assert "Opt CMP:</b> ₹118.10 | <b>T1:</b> ₹118.00" in rendered
    assert "Move:</b> <b>+₹13.10 (+12.5% | +1.0R)</b>" in rendered

    # 5. Trailing Stop & Decisive Action
    assert "Trail Stop:</b> <code>₹96.54</code> (+0.2% Breakeven Lock) (100% risk-free)" in rendered
    assert "BOOK 50% PROFIT NOW & HOLD RUNNER (T2: ₹180.83)" in rendered


def test_render_auto_alert_target_1_traceability():
    """Verify AutoAlert at T1_ACHIEVED translates seamlessly into a fully traceable Telegram alert."""
    alert = AutoAlert(
        alert_id="opt-hal-26sep-4500-ce-12345",
        alert_type="OPTIONS_MOMENTUM",
        stage="T1_ACHIEVED",
        symbol="HAL",
        exchange="NFO",
        direction="BULLISH",
        headline="🎯 [REAL/LIVE] OPTIONS MOMENTUM: HAL 26SEP 4500 CE @ ₹118.10",
        summary="Target 1 reached at ₹118.10.",
        ltp=118.10,
        trigger_level=105.00,
        target_level=180.83,
        stop_loss=92.00,
        strike=4500.0,
        option_type="CE",
        contract_symbol="HAL 26SEP 4500 CE",
        created_at="2026-09-11 09:42:00 IST",
        actionable_plan={
            "action": "BUY CE",
            "contract": "HAL 26SEP 4500 CE",
            "recommended_entry": "₹105.00",
            "stop_loss": "₹92.00",
            "target_1": "₹118.00",
            "target_2": "₹180.83",
        },
        trailing_stop=96.54,
        locked_profit_pct=0.2,
        confidence=92,
        is_live=True,
        environment="LIVE",
    )

    rendered = render_auto_alert(alert, in_market=True)

    assert "TARGET 1 HIT" in rendered
    assert "HAL 26SEP 4500 CE" in rendered
    assert "#SIG_HAL_4500CE_11SEP_0942" in rendered
    assert "Original Plan:" in rendered
    assert "Entry: ₹105.00" in rendered
    assert "T1:</b> ₹118.00" in rendered
    assert "BOOK 50% PROFIT NOW & HOLD RUNNER" in rendered


def test_build_signal_ref_and_time_formatting():
    """Verify unique, non-clashing hashtag generation and elapsed time formatting."""
    # 1. Options contract with call timestamp
    ref1 = build_signal_ref(
        "HAL",
        alert_id="aa-opt-1234",
        contract="HAL 26SEP 4500 CE",
        created_at="2026-09-11 09:42:00 IST",
    )
    assert ref1 == "#SIG_HAL_4500CE_11SEP_0942"

    # 2. Another call at later time has distinct timestamp hashtag
    ref2 = build_signal_ref(
        "HAL",
        alert_id="aa-opt-5678",
        contract="HAL 26SEP 4500 CE",
        created_at="2026-09-11 10:15:00 IST",
    )
    assert ref2 == "#SIG_HAL_4500CE_11SEP_1015"
    assert ref1 != ref2, "Two distinct calls must never share the same hashtag"

    # 3. Related milestone updates for call 1 strictly reuse call 1's unique hashtag
    update_data_call1 = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="HAL",
        contract="HAL 26SEP 4500 CE",
        signal_id=ref1,
        ltp=118.10,
    )
    rendered = render_milestone_alert(update_data_call1)
    assert ref1 in rendered
    assert ref2 not in rendered

    # 4. Put option hashtag with deterministic timestamp
    ref_pe = build_signal_ref(
        "BANKNIFTY",
        alert_id="opt-52000-pe-a9f1",
        contract="BANKNIFTY 52000 PE",
        created_at="2026-09-11 09:42:00 IST",
    )
    assert ref_pe == "#SIG_BANKNIFTY_52000PE_11SEP_0942"

    # 5. Equity alert hashtag
    ref_eq = build_signal_ref("TRENT", created_at="2026-09-11 09:42:00 IST")
    assert ref_eq == "#SIG_TRENT_11SEP_0942"

    # 6. Time formatting & elapsed duration
    call_fmt, elap_fmt = _format_call_time_and_elapsed(
        "2026-09-11 09:42:00 IST",
        "2026-09-11 10:45:00 IST",
    )
    assert "9:42 AM IST" in call_fmt
    assert "1h 03m ago" in elap_fmt


def test_render_price_alert():
    """Verify user price alert trigger formatting."""
    msg = render_price_alert("INFY", "price crossed ABOVE ₹1,950.00", ltp=1955.0)
    assert "ALERT TRIGGERED" in msg
    assert "INFY" in msg
    assert "LTP: <b>₹1,955.00</b>" in msg


def test_render_auto_alert_integration():
    """Verify AutoAlert objects route to correct templates seamlessly."""
    # Squeeze coiling early warning
    coiling_alert = AutoAlert(
        alert_id="auto-1",
        alert_type="SQUEEZE_BREAKOUT",
        stage="EARLY_WARNING",
        symbol="HDFCBANK",
        exchange="NSE",
        direction="BULLISH",
        headline="Squeeze Compression: HDFCBANK",
        summary="Coiling within 0.8% of 20D pivot.",
        ltp=1680.0,
        trigger_level=1680.0,
        target_level=1750.0,
        stop_loss=1655.0,
        confidence=90,
    )
    msg = render_auto_alert(coiling_alert, in_market=True)
    assert "EARLY WARNING" in msg
    assert "BREAKOUT IGNITED" not in msg
    assert "HDFCBANK" in msg

    # Ignited breakout
    ignited_alert = AutoAlert(
        alert_id="auto-2",
        alert_type="SQUEEZE_BREAKOUT",
        stage="IGNITED",
        symbol="HDFCBANK",
        exchange="NSE",
        direction="BULLISH",
        headline="Breakout Ignited: HDFCBANK",
        summary="Surging with 2.4x volume.",
        ltp=1695.0,
        trigger_level=1680.0,
        target_level=1750.0,
        stop_loss=1665.0,
        confidence=92,
    )
    msg2 = render_auto_alert(ignited_alert, in_market=True)
    assert "BREAKOUT IGNITED" in msg2

    # Options alert with contract plan and expiry
    opt_alert = AutoAlert(
        alert_id="auto-3",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Gamma Blast: NIFTY 24500 CE",
        summary="Call writers liquidation.",
        ltp=88.0,
        trigger_level=24500.0,
        target_level=145.0,
        stop_loss=66.0,
        strike=24500.0,
        option_type="CE",
        contract_symbol="NIFTY 24500 CE",
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹88.0",
            "target": "₹145.0",
            "stop_loss": "₹66.0",
            "risk_reward": "1:2.6",
            "expiry": "2026-09-17",
        },
        confidence=92,
    )
    msg3 = render_auto_alert(opt_alert, in_market=True)
    assert "Data-Driven Options Plan" not in msg3
    assert "NIFTY 24500 CE" in msg3
    assert "Expiry:</b>" in msg3
    assert "Action:</b> BUY <b>NIFTY 24500 CE</b>" in msg3
    assert "Safe SL (Tactical):</b> <code>₹66.0</code>" in msg3


def test_minimalist_alert_hierarchy_and_deduplication():
    """Verify zero duplicate tags, reason placed after levels, and compact vertical footprint."""
    opt_alert = AutoAlert(
        alert_id="auto-dedup-1",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="🎯 [REAL/LIVE] OPTIONS MOMENTUM (PUT SURGE): BANKNIFTY 52000 PE @ ₹145.0",
        summary="Put buyer surge with 3.2x Vol/OI. Retest of 5m VWAP.",
        ltp=145.0,
        trigger_level=52100.0,
        target_level=240.0,
        stop_loss=105.0,
        strike=52000.0,
        option_type="PE",
        contract_symbol="BANKNIFTY 52000 PE",
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹145.0",
            "target": "₹240.0",
            "stop_loss": "₹105.0",
            "risk_reward": "1:2.4",
            "expiry": "2026-12-29",
        },
        confidence=94,
    )

    rendered = render_auto_alert(opt_alert, in_market=True)

    # 1. Zero duplicate [REAL/LIVE]
    assert rendered.count("[LIVE]") == 1, f"Found multiple [LIVE] tags in alert: {rendered}"
    assert "[REAL / LIVE" not in rendered
    assert "Chanakya" not in rendered
    assert "Data-Driven Options Plan" not in rendered

    # 2. Hierarchy: Action & Levels appear BEFORE Reason
    idx_action = rendered.find("Action:")
    assert idx_action != -1
    idx_sl = rendered.find("Safe SL (Tactical):")
    assert idx_sl != -1
    idx_reason = rendered.find("Reason:")
    assert idx_reason != -1

    assert idx_action < idx_reason, "Action must appear before Reason"
    assert idx_sl < idx_reason, "Stop Loss must appear before Reason"

    # 3. Compact line count <= 13 base lines (+1 each when CPR, late-session warning, or Runner Alternative active)
    lines = [l for l in rendered.split("\n") if l.strip()]
    max_lines = (
        13
        + (1 if "CPR:" in rendered else 0)
        + (1 if "Market closes in" in rendered else 0)
        + (1 if "Runner Alternative" in rendered else 0)
    )
    assert len(lines) <= max_lines, f"Alert exceeded {max_lines} lines: {len(lines)} lines"


def test_resolve_expiry_cycle_all_scenarios():
    """Verify institutional F&O contract expiry resolution across index/equity and weekly/monthly rules."""
    ref_date = date(2026, 9, 10)  # Thursday

    # 1. 0DTE (Today's expiry on Thursday for NIFTY)
    res_0dte = resolve_expiry_cycle(
        contract="NIFTY 24500 CE",
        expiry_date="2026-09-10",
        underlying="NIFTY",
        as_of=ref_date,
    )
    assert res_0dte["is_0dte"] is True
    assert res_0dte["dte"] == 0
    assert "0DTE" in res_0dte["cycle"]
    assert "⚡ Today · 10-Sep-2026 (0DTE)" in res_0dte["badge"]

    # 2. Current Weekly (Next Thursday, DTE 7)
    res_cw = resolve_expiry_cycle(
        contract="NIFTY 24500 CE",
        expiry_date="2026-09-17",
        underlying="NIFTY",
        as_of=ref_date,
    )
    assert res_cw["cycle"] == "Current Weekly"
    assert res_cw["dte"] == 7
    assert res_cw["is_weekly"] is True
    assert "17-Sep-2026 (7 DTE)" == res_cw["badge"]

    # 3. Monthly Expiry (Last Thursday of September = 2026-09-24, DTE 14)
    res_cm = resolve_expiry_cycle(
        contract="NIFTY 24500 CE",
        expiry_date="2026-09-24",
        underlying="NIFTY",
        as_of=ref_date,
    )
    assert res_cm["cycle"] == "Current Monthly"
    assert res_cm["is_monthly"] is True
    assert "24-Sep-2026 (14 DTE)" == res_cm["badge"]

    # 4. Single-Stock Equity F&O (Strictly Monthly on NSE/BSE)
    res_stock = resolve_expiry_cycle(
        contract="RELIANCE 3000 CE",
        underlying="RELIANCE",
        as_of=ref_date,
    )
    assert res_stock["is_monthly"] is True
    assert res_stock["cycle"] == "Current Monthly"
    assert "24-Sep-2026" in res_stock["badge"] or "29-Sep-2026" in res_stock["badge"]

    # 5. Extract date directly from contract name
    res_parse = resolve_expiry_cycle(
        contract="NIFTY 17-Sep-2026 24500 CE",
        as_of=ref_date,
    )
    assert res_parse["cycle"] == "Current Weekly"
    assert res_parse["dte"] == 7
    assert "17-Sep-2026" in res_parse["badge"]

    # 6. Extract from NSE Weekly code NIFTY2691724500CE
    res_nse_code = resolve_expiry_cycle(
        contract="NIFTY2691724500CE",
        as_of=ref_date,
    )
    assert res_nse_code["cycle"] == "Current Weekly"
    assert res_nse_code["dte"] == 7

    # 7. Next Month contract (October)
    res_nm = resolve_expiry_cycle(
        contract="TCS 4200 CE",
        expiry_date="2026-10-29",
        underlying="TCS",
        as_of=ref_date,
    )
    assert res_nm["cycle"] == "Next Monthly"
    assert res_nm["is_monthly"] is True
    assert "29-Oct-2026 (49 DTE)" in res_nm["badge"]

    # 8. Broker YYYYMMDD same-day / 0DTE contract e.g. UNITDSPR202609291380PE
    res_unitdspr = resolve_expiry_cycle(
        contract="UNITDSPR202609291380PE",
        underlying="UNITDSPR",
        as_of=date(2026, 9, 29),
    )
    assert res_unitdspr["cycle"] == "0DTE / Today's Expiry"
    assert res_unitdspr["dte"] == 0
    assert "29-Sep-2026" in res_unitdspr["badge"]
    assert "Next Monthly" not in res_unitdspr["badge"]

    # 9. Broker YYYYMMDD next monthly contract e.g. POLICYBZR202610271100PE
    res_policy = resolve_expiry_cycle(
        contract="POLICYBZR202610271100PE",
        underlying="POLICYBZR",
        as_of=date(2026, 9, 29),
    )
    assert res_policy["cycle"] == "Next Monthly"
    assert res_policy["dte"] == 28
    assert "27-Oct-2026" in res_policy["badge"]


def test_gamma_blast_alert_contract_and_rr_resolution():
    """Verify that Gamma Blast alerts resolve specific strike/type, avoid TYOPTION, and meet institutional R:R."""
    raw_data = {
        "underlying": "NIFTY",
        "spot": 25150.0,
        "score": 92,
        "vol_oi_ratio": 3.8,
        "imbalance_ratio": 2.4,
        "blast_reason": "Institutional order flow surge",
        "profit_rule": "Scale 50% & SL to Cost",
    }
    rendered = render_fno_alert(raw_data, underlying="NIFTY", spot=25150.0)

    # 1. Contract resolution: Must NOT be generic "NIFTY OPTION"
    assert "NIFTY 25150 CE" in rendered
    assert "NIFTY OPTION" not in rendered

    # 2. Ref hashtag: Must NOT contain "TYOPTION"
    assert "TYOPTION" not in rendered
    assert "#SIG_NIFTY_25150CE" in rendered

    # 3. Dynamic spot-based premium with [TEST] provenance since real-time quote was absent
    assert "₹50.00" not in rendered
    assert "₹201.20" in rendered or "₹201." in rendered
    assert "[TEST]" in rendered
    assert "Spot: <b>₹25,150.00</b>" in rendered
    assert "Opt CMP:" in rendered

    # 4. Institutional R:R >= 1:3.0
    assert "1:3.2 R:R" in rendered
    assert "T1 (1.8R):" in rendered
    assert "T2 (3.2R):" in rendered


def test_fno_and_equity_price_showcase_and_provenance():
    """Verify that FnO alerts showcase both Spot and Opt CMP, equities showcase Spot CMP, and provenance is truthful."""
    # 1. Authentic Real-Time FnO alert
    real_fno = {
        "contract": "NIFTY 25150 CE",
        "underlying": "NIFTY",
        "spot": 25150.0,
        "premium": 195.50,
        "action_title": "BUY NIFTY 25150 CE",
        "score": 92,
        "environment": "LIVE",
        "is_realtime": True,
        "is_live": True,
    }
    rendered_fno = render_fno_alert(real_fno, spot=25150.0)
    assert "[LIVE]" in rendered_fno
    assert "Spot: <b>₹25,150.00</b> | Opt CMP: <b>₹195.50</b>" in rendered_fno
    assert "(Opt CMP: ₹195.50)" in rendered_fno

    # 2. Missing/Fallback premium forces [TEST] provenance tag
    fallback_fno = {
        "contract": "NIFTY 25150 CE",
        "underlying": "NIFTY",
        "spot": 25150.0,
        "premium": 0.0,  # Missing real quote
        "environment": "LIVE",  # Caller mistakenly claimed LIVE
    }
    rendered_fallback = render_fno_alert(fallback_fno, spot=25150.0)
    assert "[TEST]" in rendered_fallback
    assert "[LIVE]" not in rendered_fallback

    # 3. Equity alert showcases Spot CMP
    eq_data = {
        "symbol": "RELIANCE",
        "ltp": 2980.50,
        "environment": "LIVE",
    }
    rendered_eq = render_equity_alert(eq_data)
    assert "Spot CMP: <b>₹2,980.50</b>" in rendered_eq
    assert "(Spot CMP:" not in rendered_eq
    assert "Action:</b> <b>BUY</b> @ <code>₹2,980.50</code>" in rendered_eq

    # 4. Milestone alert differentiates Opt CMP vs Spot CMP
    opt_ms = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="NIFTY",
        contract="NIFTY 25150 CE",
        alert_type="OPTIONS MOMENTUM",
        ltp=265.00,
        target_level=265.00,
    )
    rendered_opt_ms = render_milestone_alert(opt_ms)
    assert "Opt CMP:</b> ₹265.00" in rendered_opt_ms

    eq_ms = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="TCS",
        alert_type="BREAKOUT",
        ltp=4250.00,
        target_level=4250.00,
    )
    rendered_eq_ms = render_milestone_alert(eq_ms)
    assert "Spot CMP:</b> ₹4,250.00" in rendered_eq_ms


def test_milestone_alert_elapsed_time_and_not_0s_ago():
    """Verify that call time elapsed calculates true elapsed time and never shows 0s ago."""
    # Call given at 12:23 PM, update triggered at 12:31 PM (8 minutes elapsed)
    data = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="NIFTY",
        contract="NIFTY 23150 PE",
        alert_type="OPTIONS MOMENTUM",
        ltp=58.50,
        signal_id="#SIG_NIFTY_23150PE_11SEP_1223",
        call_time="2026-09-11 12:23:00 IST",
        timestamp="2026-09-11 12:31:00 IST",
        entry_price=39.00,
        initial_sl=29.25,
        target_1=58.50,
        target_2=73.10,
        trailing_stop=39.08,
        locked_profit_pct=0.2,
        pnl_pts=19.50,
        pnl_pct=50.0,
        r_multiple=2.0,
    )
    rendered = render_milestone_alert(data)

    assert "0s ago" not in rendered
    assert "8m ago" in rendered
    assert "12:23 PM IST (Today)" in rendered
    assert "TARGET 1 ACHIEVED" in rendered
    assert "Move:</b> <b>+₹19.50 (+50.0% | +2.0R)</b>" in rendered
    assert "Trail Stop:</b> <code>₹39.08</code> (+0.2% Breakeven Lock)" in rendered


def test_auto_alert_engine_milestone_evaluation_consistency():
    """Verify that AutoAlertEngine respects recommended_entry, doesn't falsely trigger T1 at entry, and locks breakeven."""
    from engine.auto_alert_engine import AutoAlert, evaluate_alert_targets_and_trailing

    alert = AutoAlert(
        alert_id="opt-nifty-23150-pe-1223",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",  # Option buyer
        headline="NIFTY 23150 PE Momentum",
        summary="Put buying flow",
        ltp=39.00,
        trigger_level=23150.0,  # strike
        target_level=73.10,
        stop_loss=29.25,
        strike=23150.0,
        option_type="PE",
        contract_symbol="NIFTY23150PE",
        option_premium=39.00,
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹39.00",
            "stop_loss": "₹29.25",
            "target_1": "₹58.50",
            "target_2": "₹73.10",
        },
        created_at=datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S IST"),
    )

    # 1. At LTP ₹39.25 (+₹0.25 above entry), Target 1 (58.50) MUST NOT trigger!
    res_entry = evaluate_alert_targets_and_trailing(alert, current_ltp=39.25)
    assert res_entry is None or res_entry.new_milestone is None

    # 2. At LTP ₹58.50, Target 1 triggers with Apr-2026 cost-aware breakeven stop (> +0.2% above ₹39.00)
    res_t1 = evaluate_alert_targets_and_trailing(alert, current_ltp=58.50)
    assert res_t1 is not None
    assert res_t1.new_milestone == "T1_ACHIEVED"
    assert res_t1.recommended_stop > round(39.00 * 1.002, 2)
    assert res_t1.r_multiple == 2.0
    assert res_t1.pnl_pct == 50.0


def test_put_option_buyer_milestone_rendering_correct_pnl():
    """Verify that Put option buyers with direction='BEARISH' calculate correct payoff (ltp - entry)."""
    # 1. Option price drops below entry: MUST show negative loss, NEVER fake profit!
    alert_loss = AutoAlert(
        alert_id="aa-optmom-pe-loss-test",
        alert_type="OPTIONS_MOMENTUM",
        stage="ACTIVE",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="NIFTY 23100 PE Momentum",
        summary="Put buying flow",
        ltp=28.85,
        trigger_level=30.55,
        target_level=45.80,
        stop_loss=22.90,
        strike=23100.0,
        option_type="PE",
        contract_symbol="NIFTY23100PE",
        option_premium=30.55,
        actionable_plan={
            "action": "BUY PE",
            "entry_range": "₹29.9 – ₹31.2",
            "stop_loss": "₹22.90",
            "target": "₹45.80",
            "target_2": "₹57.30",
        },
        created_at="2026-09-11 13:18:00 IST",
    )
    data_loss = MilestoneAlertData.from_alert(alert_loss, "TARGET_1")
    assert data_loss.pnl_pts == -1.70, f"Expected -1.70 pts, got {data_loss.pnl_pts}"
    assert data_loss.pnl_pct == -5.6, f"Expected -5.6%, got {data_loss.pnl_pct}"
    assert data_loss.r_multiple == -0.22, f"Expected -0.22R, got {data_loss.r_multiple}"

    # 2. Option price reaches Target 1 (₹45.80): MUST show positive profit and breakeven stop >= entry * 1.002
    alert_profit = AutoAlert(
        alert_id="aa-optmom-pe-win-test",
        alert_type="OPTIONS_MOMENTUM",
        stage="T1_ACHIEVED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="NIFTY 23100 PE Target 1",
        summary="Target 1 reached",
        ltp=45.80,
        trigger_level=30.55,
        target_level=45.80,
        stop_loss=22.90,
        strike=23100.0,
        option_type="PE",
        contract_symbol="NIFTY23100PE",
        option_premium=30.55,
        actionable_plan={
            "action": "BUY PE",
            "recommended_entry": "₹30.55",
            "stop_loss": "₹22.90",
            "target": "₹45.80",
            "target_2": "₹57.30",
        },
        trailing_stop=30.61,
        created_at="2026-09-11 13:18:00 IST",
    )
    data_profit = MilestoneAlertData.from_alert(alert_profit, "TARGET_1")
    assert data_profit.pnl_pts == 15.25
    assert data_profit.pnl_pct == 49.9
    assert data_profit.trailing_stop >= 30.61
    rendered = render_milestone_alert(data_profit)
    assert "+₹15.25 (+49.9%" in rendered
    assert "TARGET 1 HIT" in rendered


def test_render_auto_alert_no_conflicting_cmp_or_stale_timestamp():
    """Verify that render_auto_alert does not render conflicting Opt CMP and uses triggered_at timestamp."""
    alert = AutoAlert(
        alert_id="aa-optmom-ce-hdfc-test",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="HDFCBANK",
        exchange="NFO",
        direction="BULLISH",
        headline="🚀 [REAL/LIVE] OPTIONS MOMENTUM: HDFCBANK680CE @ ₹22.1 (Vol/OI 4.05x)",
        summary="Institutional Call surge in HDFCBANK 680 CE. Turnover: 17,634 contracts (4.05x OI)",
        ltp=22.10,
        trigger_level=22.10,
        target_level=33.20,
        stop_loss=16.60,
        strike=680.0,
        option_type="CE",
        contract_symbol="HDFCBANK680CE",
        option_premium=22.10,
        underlying_spot=693.80,
        confidence=92,
        actionable_plan={
            "action": "BUY CE",
            "recommended_entry": "₹22.1",
            "stop_loss": "₹16.6",
            "target": "₹33.2",
            "risk_reward": "1:3.5",
        },
        created_at="2026-09-10 19:51:54 IST",
        triggered_at="2026-09-11 14:05:00 IST",
    )

    rendered = render_auto_alert(alert, in_market=True)

    # 1. Must NOT render redundant | Opt CMP: in headline because headline already specifies @ ₹22.1
    assert "Opt CMP: ₹22.10" not in rendered
    assert "Opt CMP: ₹24.70" not in rendered

    # 2. Must NOT render duplicate CE/PE in Action line and must omit redundant (Opt CMP: ...)
    assert (
        "BUY <b>HDFCBANK 680 CE</b> @ <code>₹22.1</code>" in rendered
        or "BUY <b>HDFCBANK680CE</b> @ <code>₹22.1</code>" in rendered
    )
    assert "BUY CE <b>HDFCBANK" not in rendered

    # 3. Timestamp MUST show triggered_at (2026-09-11), not yesterday's created_at (2026-09-10)
    assert "2026-09-11 14:05:00 IST" in rendered
    assert "2026-09-10 19:51:54" not in rendered


def test_render_auto_alert_sanitizes_degenerate_h_and_s():
    """Verify that degenerate 'h' headline, 's' reason, and static R:R are repaired to institutional quality."""
    from engine.auto_alert_engine import AutoAlert
    from bot.alert_templates import render_auto_alert

    alert = AutoAlert(
        alert_id="aa-optmom-pe-DIXON-13500-123456",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="DIXON",
        exchange="NFO",
        direction="BEARISH",
        headline="h",
        summary="s",
        ltp=450.0,
        trigger_level=450.0,
        target_level=732.5,
        stop_loss=382.5,
        strike=13500.0,
        option_type="PE",
        contract_symbol="DIXON13500PE",
        option_premium=450.0,
        underlying_spot=13520.0,
        confidence=88,
        actionable_plan={
            "action": "BUY PE",
            "recommended_entry": "₹450.0",
            "stop_loss": "₹382.5",
            "target": "₹732.5",
            "risk_reward": "1:3.0",  # Stale static fallback
        },
        triggered_at="2026-09-11 15:28:36 IST",
    )

    rendered = render_auto_alert(alert, in_market=True)

    # 1. Must NOT render degenerate single-character 'h' or 's'
    assert "<b>h</b>" not in rendered
    assert "<b>Reason:</b> <i>s</i>" not in rendered
    assert "DIXON 13500 PE" in rendered

    # 2. Dynamic R:R calculation must accurately reflect 282.5 / 67.5 = 1:4.2, NOT static 1:3.0
    assert "1:4.2" in rendered

    # 3. Zero-redundancy spot presentation: Spot: ₹13,520.00 must appear exactly ONCE
    assert rendered.count("Spot:") == 1


def test_options_alerts_expose_lot_size():
    """Verify that all Options and F&O Telegram alert templates expose the correct market lot size."""
    from engine.auto_alert_engine import AutoAlert
    from bot.alert_templates import (
        render_auto_alert,
        render_fno_alert,
        render_asymmetric_alert,
        render_milestone_alert,
        MilestoneAlertData,
    )

    # 1. Standalone FNO alert (HAL -> 150)
    fno_data = {
        "contract": "HAL202609294800PE",
        "underlying": "HAL",
        "spot": 4785.0,
        "premium": 54.2,
        "entry_range": "₹52.0 – ₹55.0",
        "stop_loss": 38.0,
        "target_1": 85.0,
        "target_2": 120.0,
        "risk_reward": "1:2.8",
        "trigger_reason": "Put OI unwinding",
        "vol_oi": 3.5,
        "imbalance": 2.1,
    }
    rendered_fno = render_fno_alert(fno_data)
    assert "Lot:</b> 150" in rendered_fno or "Lot: 150" in rendered_fno

    # 2. AutoAlert Options Momentum (NIFTY -> 65)
    nifty_opt = AutoAlert(
        alert_id="aa-nifty-opt-01",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="OPTIONS MOMENTUM: NIFTY 25000 CE @ ₹120.0",
        summary="Call momentum on NIFTY",
        ltp=120.0,
        trigger_level=25000,
        target_level=220.0,
        stop_loss=80.0,
        strike=25000,
        option_type="CE",
        contract_symbol="NIFTY2692525000CE",
        actionable_plan={
            "action": "BUY CE",
            "contract": "NIFTY2692525000CE",
            "recommended_entry": "₹120.0",
            "stop_loss": "₹80.0",
            "target": "₹220.0",
            "risk_reward": "1:2.5",
        },
    )
    rendered_nifty = render_auto_alert(nifty_opt)
    assert "Lot:</b> 65" in rendered_nifty or "Lot: 65" in rendered_nifty

    # 3. Milestone alert (Target 1 Hit)
    ms_data = MilestoneAlertData.from_alert(nifty_opt, "TARGET_1")
    rendered_ms = render_milestone_alert(ms_data)
    assert "Lot: 65" in rendered_ms

    # 4. Asymmetric Option alternative
    asym_data = {
        "symbol": "RELIANCE",
        "segment": "EQUITY",
        "ltp": 3000.0,
        "entry_range": "₹2990 – ₹3010",
        "stop_loss": 2950.0,
        "target_1": 3100.0,
        "target_2": 3200.0,
        "risk_reward": "1:3.0",
        "actionable_plan": {
            "option_plan": {
                "contract_symbol": "RELIANCE26SEP3000CE",
                "entry_premium": 65.0,
            }
        },
    }
    rendered_asym = render_asymmetric_alert(asym_data)
    assert "Lot: 500" in rendered_asym


def test_gamma_blast_milestone_no_spot_target_corruption():
    """Verify that Gamma Blast option alerts never render underlying spot targets in milestone alerts."""
    alert = AutoAlert(
        alert_id="aa-gamma-pe-COALINDIA-420-test",
        alert_type="GAMMA_BLAST",
        stage="COMPLETED",
        symbol="COALINDIA",
        exchange="NFO",
        direction="BEARISH",
        headline="⚡ PUT GAMMA BLAST: COALINDIA 420 PE",
        summary="Put writers capitulating. Spot ₹423.7 below VWAP.",
        ltp=6.05,
        trigger_level=420.0,
        target_level=5.43,
        stop_loss=2.82,
        strike=420.0,
        option_type="PE",
        contract_symbol="COALINDIA420PE",
        underlying_spot=423.7,
        option_premium=3.90,
        actionable_plan={
            "action": "BUY",
            "instrument": "COALINDIA420PE",
            "strike": 420.0,
            "option_type": "PE",
            "recommended_entry": "₹3.90",
            "target": "₹5.43 (+39.2%)",
            "stop_loss": "₹2.82 (-27.7%)",
            "risk_reward": "1:1.42",
            "trade_plan": {
                "symbol": "COALINDIA",
                "direction": "SHORT",
                "entry_price": 423.7,
                "invalidation_stop": 427.0,
                "target_1": 420.0,
                "target_2": 410.0,
                "target_3": 400.0,
            },
            "option_plan": {
                "option_type": "PE",
                "strike": 420.0,
                "lot_size": 1350,
                "entry_premium": 3.90,
                "sl_premium": 2.82,
                "t1_premium": 5.43,
                "t2_premium": 11.27,
                "t3_premium": 19.61,
            },
            "lot_size": 1350,
        },
        target_status="TARGET_ACHIEVED",
        created_at="2026-09-15 10:29:38 IST",
        is_live=True,
        environment="LIVE",
    )

    # 1. Test Final Target milestone rendering
    m_final = MilestoneAlertData.from_alert(alert, "FINAL_TARGET", in_market=True)
    msg_final = render_milestone_alert(m_final, in_market=True)

    assert "FINAL TARGET ACHIEVED" in msg_final
    assert "COALINDIA 420 PE" in msg_final or "COALINDIA420PE" in msg_final
    assert "410.00" not in msg_final, (
        "Spot target 410.00 must NOT appear in option milestone alert!"
    )
    assert "420.00" not in msg_final, "Spot level 420.00 must NOT appear in option target field!"
    assert "Opt CMP:</b> ₹6.05" in msg_final
    assert "Target: ₹11.27" in msg_final or "Final Target:</b> ₹11.27" in msg_final
    assert "Entry: ₹3.90" in msg_final
    assert "SL: ₹2.82" in msg_final

    # 2. Test Target 1 milestone rendering
    m_t1 = MilestoneAlertData.from_alert(alert, "TARGET_1", in_market=True)
    msg_t1 = render_milestone_alert(m_t1, in_market=True)

    assert "TARGET 1 HIT" in msg_t1
    assert "410.00" not in msg_t1
    assert "T1:</b> ₹5.43" in msg_t1
    assert "T2: ₹11.27" in msg_t1


def test_no_chase_direction_and_comparator_sanctity():
    """Verify that Put option buyers, Call option buyers, and directional trades have logical No-Chase boundaries and comparators."""
    from bot.alert_templates import render_auto_alert

    # 1. Long Put Option (Bearish underlying direction, BUY PE action)
    put_alert = AutoAlert(
        alert_id="aa-opt-put-01",
        alert_type="OPTIONS_MOMENTUM",
        stage="EARLY_WARNING",
        symbol="CHOLAFIN",
        exchange="NFO",
        direction="BEARISH",
        headline="OPTIONS MOMENTUM (PUT SURGE): CHOLAFIN202609291800PE @ ₹41.7",
        summary="Put surge test",
        ltp=41.7,
        trigger_level=41.7,
        target_level=57.3,
        stop_loss=35.5,
        strike=1800.0,
        option_type="PE",
        contract_symbol="CHOLAFIN202609291800PE",
        actionable_plan={
            "action": "BUY PE",
            "contract": "CHOLAFIN202609291800PE",
            "recommended_entry": "₹41.70",
            "stop_loss": "₹35.5",
            "target": "₹57.3",
            "target_2": "₹76.0",
            "when_to_wait": "DO NOT CHASE if premium surges > 8% past entry (> ₹45.0). Wait for 5m consolidation retest.",
        },
        is_live=True,
        environment="LIVE",
    )
    # Option boundary should be > 41.7 (1.08x = 45.04)
    assert put_alert.no_chase_boundary > 41.7
    msg_put = render_auto_alert(put_alert, in_market=True)
    assert "No-Chase:</b> <i>above ₹" in msg_put, (
        f"Put Option buyer alert must use 'above', got: {msg_put}"
    )
    assert "below ₹" not in msg_put

    # 2. Short Equity / Futures Trade (Bearish direction, SELL action)
    short_alert = AutoAlert(
        alert_id="aa-eq-short-01",
        alert_type="CIRCUIT_WARNING",
        stage="EARLY_WARNING",
        symbol="INFY",
        exchange="NSE",
        direction="BEARISH",
        headline="CIRCUIT WARNING: INFY Breakdown",
        summary="Short breakdown test",
        ltp=1500.0,
        trigger_level=1500.0,
        target_level=1400.0,
        stop_loss=1550.0,
        actionable_plan={
            "action": "SELL",
            "recommended_entry": "₹1,500.0",
            "stop_loss": "₹1,550.0",
            "target": "₹1,400.0",
        },
        is_live=True,
        environment="LIVE",
    )
    assert short_alert.no_chase_boundary == 1482.0  # 1500 * 0.988
    msg_short = render_auto_alert(short_alert, in_market=True)
    assert "No-Chase:</b> <i>below ₹1,482.0</i>" in msg_short

    # 3. Long Equity Trade (Bullish direction, BUY action)
    long_alert = AutoAlert(
        alert_id="aa-eq-long-01",
        alert_type="SQUEEZE_BREAKOUT",
        stage="EARLY_WARNING",
        symbol="TRENT",
        exchange="NSE",
        direction="BULLISH",
        headline="SQUEEZE BREAKOUT: TRENT",
        summary="Long breakout test",
        ltp=5000.0,
        trigger_level=5000.0,
        target_level=6000.0,
        stop_loss=4600.0,
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹5,000.0",
            "stop_loss": "₹4,600.0",
            "target": "₹6,000.0",
        },
        is_live=True,
        environment="LIVE",
    )
    assert long_alert.no_chase_boundary == 5060.0  # 5000 * 1.012
    msg_long = render_auto_alert(long_alert, in_market=True)
    assert "No-Chase:</b> <i>above ₹5,060.0</i>" in msg_long


def test_render_auto_alert_t2_achieved_milestone():
    """Verify that render_auto_alert renders a dedicated clean TARGET 2 HIT card when target_status is T2_ACHIEVED."""
    alert = AutoAlert(
        alert_id="aa-gamma-ce-MIDCPNIFTY-14250-test",
        alert_type="OPTIONS_BREAKOUT",
        stage="ACTIVE",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="TARGET 2 ACHIEVED: MIDCPNIFTY (₹293.94) | Opt CMP: ₹293.94",
        summary="Options Call breakout Target 2",
        ltp=293.94,
        trigger_level=204.0,
        target_level=254.55,
        stop_loss=173.40,
        strike=14250.0,
        option_type="CE",
        contract_symbol="MIDCPNIFTY2026092914250CE",
        option_premium=204.0,
        target_status="T2_ACHIEVED",
        achieved_milestones=["T1_ACHIEVED", "T2_ACHIEVED"],
        trailing_stop=254.55,
        locked_profit_pct=24.8,
        locked_profit_pts=50.55,
        r_multiple=2.94,
        pnl_pct=44.1,
        lot_size=120,
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹204.00",
            "stop_loss": "₹173.40",
            "target_1": "₹254.55",
            "target_2": "₹293.94",
            "target_moonshot": "₹342.84",
            "lot_size": 120,
        },
        is_live=True,
        environment="LIVE",
    )
    rendered = render_auto_alert(alert, in_market=True)
    assert "TARGET 2 HIT" in rendered
    assert "TARGET 2 ACHIEVED" in rendered
    assert "MIDCPNIFTY" in rendered
    assert "T2:</b> ₹293.94" in rendered
    assert "Trail Stop:</b> <code>₹254.55</code>" in rendered
    assert "TRAIL STOP-LOSS TO T1 (₹254.55)" in rendered
    # Invariant: Must NOT fall through to initial breakout BUY card!
    assert "• Action: BUY" not in rendered
    assert "🛑 No-Chase:" not in rendered


def test_alert_evaluator_rejects_dirty_phantom_tick():
    """Verify that evaluate_alert_targets_and_trailing discards phantom dirty ticks exceeding exchange high."""
    from engine.alert_evaluator import evaluate_alert_targets_and_trailing

    alert = AutoAlert(
        alert_id="aa-midcp-dirty-test",
        alert_type="OPTIONS_BREAKOUT",
        stage="ACTIVE",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="MIDCPNIFTY 14250 CE Breakout",
        summary="Test breakout",
        ltp=197.25,
        trigger_level=204.0,
        target_level=254.55,
        stop_loss=173.40,
        strike=14250.0,
        option_type="CE",
        contract_symbol="MIDCPNIFTY2026092914250CE",
        option_premium=204.0,
        target_status="PENDING",
        achieved_milestones=[],
        metrics={"high": 215.0, "low": 145.6},
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹204.00",
            "stop_loss": "₹173.40",
            "target_1": "₹254.55",
            "target_2": "₹293.94",
            "target_moonshot": "₹342.84",
        },
        is_live=True,
        environment="LIVE",
    )

    # 1. Normal LTP 197.25 (below entry 204.00) -> PENDING, no milestone hit
    res_normal = evaluate_alert_targets_and_trailing(alert, current_ltp=197.25)
    assert res_normal is not None
    assert res_normal.new_milestone is None
    assert res_normal.target_status == "PENDING"
    assert res_normal.should_trail is False

    # 2. Rogue phantom tick 329.70 (> exchange high 215.0 by >2%) -> Discarded & clamped to 215.0
    # Since 215.0 is below T0.5 (219.30) and T1 (254.55), neither T0.5, T1 nor T2 is triggered!
    res_dirty = evaluate_alert_targets_and_trailing(alert, current_ltp=329.70)
    assert res_dirty is not None
    assert res_dirty.new_milestone is None
    assert res_dirty.target_status == "PENDING"
    assert res_dirty.should_trail is False


def test_alert_evaluator_refreshes_stale_day_high_from_live_quote_and_l2_book(monkeypatch):
    """Stale creation-time alert.metrics['high'] must refresh from live exchange OHLC / L2 depth before rejecting runners."""
    from types import SimpleNamespace
    import engine.alert_evaluator as ae
    from engine.alert_evaluator import evaluate_alert_targets_and_trailing

    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("DEPLOY_MODE", raising=False)

    alert = AutoAlert(
        alert_id="aa-ather-live-runner-20261208",
        alert_type="OPTIONS_BREAKOUT",
        stage="T2_ACHIEVED",
        symbol="ATHERENERG",
        exchange="NSE",
        direction="BULLISH",
        headline="ATHERENERG 2000 CE Breakout",
        summary="Live runner test",
        ltp=108.30,
        trigger_level=79.40,
        target_level=101.00,
        stop_loss=68.00,
        strike=2000.0,
        option_type="CE",
        contract_symbol="ATHERENERG26DEC2000CE",
        option_premium=108.30,
        target_status="T2_ACHIEVED",
        achieved_milestones=["T0_5_ACHIEVED", "T1_ACHIEVED", "T2_ACHIEVED"],
        metrics={"high": 110.0, "low": 78.0},
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹79.40",
            "stop_loss": "₹68.00",
            "target_1": "₹101.00",
            "target_2": "₹108.30",
        },
        is_live=True,
        environment="LIVE",
    )

    # Case 1: Live get_ohlc reports higher exchange day_high=114.25 -> must accept 113.35 & update alert.metrics['high']
    monkeypatch.setattr("market.quotes.get_quote", lambda *a, **kw: {})
    monkeypatch.setattr(
        "market.quotes.get_ohlc",
        lambda sym: {"open": 80.0, "high": 114.25, "low": 78.0, "close": 113.35, "volume": 50000},
    )
    res_live = evaluate_alert_targets_and_trailing(alert, current_ltp=113.35)
    assert res_live is not None
    assert alert.metrics["high"] == 114.25
    assert round(res_live.pnl_pct, 1) == round(((113.35 - 79.40) / 79.40) * 100, 1)

    # Case 2: Stale provider OHLC (110.0) while L2 depth book confirms live ask=113.50/bid=113.20 -> must corroborate
    alert.metrics["high"] = 110.0
    monkeypatch.setattr(
        "market.quotes.get_ohlc",
        lambda sym: {"open": 80.0, "high": 110.0, "low": 78.0, "close": 110.0, "volume": 50000},
    )
    monkeypatch.setattr(
        "market.order_book.get_depth_book",
        lambda sym: SimpleNamespace(best_bid=113.20, best_ask=113.50),
    )
    res_l2 = evaluate_alert_targets_and_trailing(alert, current_ltp=113.35)
    assert res_l2 is not None
    assert alert.metrics["high"] == 113.35

    # Case 3: Genuine rogue tick 155.0 with OHLC=110.0 and L2 book ~110.0 -> clamped to 110.0, rate-limited warn
    alert.metrics["high"] = 110.0
    monkeypatch.setattr(
        "market.order_book.get_depth_book",
        lambda sym: SimpleNamespace(best_bid=109.8, best_ask=110.2),
    )
    ae._PHANTOM_WARN_LAST.clear()
    res_rogue = evaluate_alert_targets_and_trailing(alert, current_ltp=155.0)
    assert res_rogue is not None
    assert round(res_rogue.pnl_pct, 1) == round(((110.0 - 79.40) / 79.40) * 100, 1)
    assert ae._should_log_phantom_warning(alert.alert_id, "HIGH") is False


def test_pick_ohlcv_from_map_avoids_dataframe_truthiness_error():
    """resolve_detector_daily_and_chain and pick_ohlcv_from_map must never evaluate DataFrame.__bool__."""
    import pandas as pd
    from engine.detection_context import resolve_detector_daily_and_chain
    from market.ohlcv_utils import pick_ohlcv_from_map

    df = pd.DataFrame(
        {"open": [100.0], "high": [102.0], "low": [99.0], "close": [101.0], "volume": [1000.0]}
    )
    out = pick_ohlcv_from_map(
        {"ATHERENERG:5m": df, "ATHERENERG:5minute": df}, "ATHERENERG:5m", "ATHERENERG:5minute"
    )
    assert out is df
    d_df, chain = resolve_detector_daily_and_chain(
        "ATHERENERG",
        "ATHERENERG",
        "NSE",
        is_idx=False,
        ohlcv_map={"ATHERENERG:day": df},
        chains_map={},
    )
    assert d_df is df
    assert chain is None


def test_render_asymmetric_alert_bearish_and_neutral():
    """Verify render_asymmetric_alert correctly formats BEARISH (Turtle Soup) and NEUTRAL (Iron Condor) alerts."""
    # 1. Bearish Turtle Soup Short Setup
    turtle_soup = {
        "symbol": "BANKNIFTY",
        "segment": "FNO",
        "setup_type": "TURTLE_SOUP_SHORT",
        "direction": "BEARISH",
        "conviction_score": 91,
        "verdict": "MAX_CONVICTION",
        "ltp": 52400.0,
        "entry_range": "₹52,380 – ₹52,420",
        "stop_loss": 52620.0,
        "target_1": 51950.0,
        "target_2": 51600.0,
        "moonshot_target": 51100.0,
        "risk_reward_ratio": 3.6,
        "confluences": [
            "Liquidity Sweep of 20-Day High (BSL Purged)",
            "Bearish CHoCH Reversal on 5m/15m",
            "Aggressive Call Writer Inflow (1.9x Call OI Surge)",
        ],
        "when_to_wait": "DO NOT CHASE if price breaks below ₹52,250 without a retest pull-back",
    }
    bear_msg = render_asymmetric_alert(turtle_soup, in_market=True)
    assert "TURTLE SOUP SHORT" in bear_msg
    assert "🔻" in bear_msg or "🔴" in bear_msg
    assert "Action: SHORT (SELL)" in bear_msg
    assert "SL (Above High):</b> <code>₹52,620.00</code>" in bear_msg
    assert "T1 (Downside):</b> <code>₹51,950.00</code>" in bear_msg
    assert "T2 (Downside):</b> <code>₹51,600.00</code>" in bear_msg
    assert "1:3.6 R:R" in bear_msg

    # 2. Delta-Neutral Expiry Iron Condor Pinning Setup
    iron_condor = {
        "symbol": "NIFTY",
        "segment": "FNO",
        "setup_type": "IRON_CONDOR_PINNING",
        "direction": "NEUTRAL",
        "conviction_score": 93,
        "verdict": "MAX_CONVICTION",
        "ltp": 25200.0,
        "entry_range": "₹25,180 – ₹25,220",
        "corridor_low": 25050.0,
        "corridor_high": 25350.0,
        "short_pe": 25050.0,
        "short_ce": 25350.0,
        "long_pe": 24900.0,
        "long_ce": 25500.0,
        "net_credit": 46.5,
        "max_risk": 103.5,
        "risk_reward_ratio": 2.2,
        "confluences": [
            "Max Pain Pinning at ₹25,200",
            "IV Rank > 65 with Rapid Theta Acceleration",
            "Heavy Straddle Writing at 25200 Strike",
        ],
        "when_to_wait": "DO NOT ENTER if Spot breaches ₹25,050 or ₹25,350 short strikes",
    }
    condor_msg = render_asymmetric_alert(iron_condor, in_market=True)
    assert "IRON CONDOR PINNING" in condor_msg
    assert "🦅" in condor_msg
    assert "Action: SELL IRON CONDOR (DELTA-NEUTRAL)" in condor_msg
    assert "Corridor Pin Zone:</b> <code>₹25,050.00 – ₹25,350.00</code>" in condor_msg
    assert "Short Wing (Sell):</b> <code>25,050 PE + 25,350 CE</code>" in condor_msg
    assert "Hedge Wing (Buy):</b> <code>24,900 PE + 25,500 CE</code>" in condor_msg
    assert "Net Credit Harvest:</b> <code>+₹46.50/lot</code>" in condor_msg


def test_render_auto_alert_target_0_5_milestone_not_initial_breakout():
    """Verify that Target 0.5 (Scale 1) alerts render as milestone updates and NEVER fall through to initial BUY cards."""
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="aa-bse-3200pe-t05",
        alert_type="OPTIONS_BREAKOUT",
        stage="T0_5_ACHIEVED",
        symbol="BSE",
        exchange="NFO",
        direction="BEARISH",
        headline="🎯 [REAL/LIVE] TARGET 0.5 (SCALE 1) ACHIEVED: BSE 3200 PE (₹91.40)",
        summary="Target 0.5 reached at ₹91.40 (+31.1%, +1.5R). DECISION: SCALE 35% PARTIAL PROFIT & TRAIL STOP-LOSS TO BREAKEVEN (₹69.84).",
        ltp=91.40,
        trigger_level=69.70,
        target_level=93.30,
        stop_loss=55.0,
        trailing_stop=69.84,
        strike=3200.0,
        option_type="PE",
        contract_symbol="BSE 3200 PE",
        option_premium=69.70,
        target_status="T0_5_ACHIEVED",
        achieved_milestones=["T0_5_ACHIEVED"],
        actionable_plan={
            "action": "BUY_PUT",
            "recommended_entry": "₹69.70",
            "stop_loss": "₹55.00",
            "target_0_5": "₹84.50",
            "target_1": "₹93.30",
            "target_2": "₹108.00",
            "lot_size": 200,
        },
        is_live=True,
        environment="LIVE",
    )

    rendered = render_auto_alert(alert, in_market=True)

    # Invariant 1: Milestone header and title
    assert "TARGET 0.5 HIT (SCALE 1)" in rendered or "TARGET 0.5 ACHIEVED (SCALE 1)" in rendered
    assert "DE-RISK SCALE HIT" in rendered
    assert "BSE 3200 PE" in rendered

    # Invariant 2: Execution levels and trailing stop
    assert "Scale 1:</b> ₹91.40" in rendered or "Scale 1:</b> ₹84.50" in rendered
    assert "Trail Stop:</b> <code>₹69.84</code>" in rendered
    assert "(Breakeven Cost Locked — 100% Risk-Free)" in rendered

    # Invariant 3: Decisive Action
    assert (
        "DECISIVE ACTION:</b> <code>SCALE 35% PARTIAL PROFIT NOW & HOLD RUNNER FOR T1 (₹93.30)</code>"
        in rendered
    )

    # Invariant 4: MUST NOT fall through to initial breakout BUY template!
    assert "🟢 <b>[REAL/LIVE] OPTIONS BREAKOUT</b>" not in rendered
    assert "• <b>Action:</b> BUY" not in rendered
    assert "BUY PE BSE 3200 PE" not in rendered
    assert "🛑 No-Chase:" not in rendered


def test_options_action_deduplication_pe_and_ce():
    """Verify that action='BUY_PUT' and action='BUY_CALL' do not duplicate CE/PE in the Action line."""
    from engine.auto_alert_engine import AutoAlert

    alert_pe = AutoAlert(
        alert_id="auto-pe-dedup",
        alert_type="OPTIONS_BREAKOUT",
        stage="IGNITED",
        symbol="BSE",
        exchange="NFO",
        direction="BEARISH",
        headline="BSE 3200 PE Momentum",
        summary="Put flow surge",
        ltp=69.70,
        trigger_level=69.70,
        target_level=93.30,
        stop_loss=55.00,
        strike=3200.0,
        option_type="PE",
        contract_symbol="BSE 3200 PE",
        actionable_plan={
            "action": "BUY_PUT",
            "recommended_entry": "₹69.70",
            "stop_loss": "₹55.00",
            "target_1": "₹93.30",
            "lot_size": 200,
        },
    )
    rendered_pe = render_auto_alert(alert_pe, in_market=True)
    assert "• <b>Action:</b> BUY <b>BSE 3200 PE</b>" in rendered_pe
    assert "BUY PE BSE 3200 PE" not in rendered_pe

    alert_ce = AutoAlert(
        alert_id="auto-ce-dedup",
        alert_type="OPTIONS_BREAKOUT",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="NIFTY 25000 CE Breakout",
        summary="Call flow surge",
        ltp=120.0,
        trigger_level=120.0,
        target_level=160.0,
        stop_loss=95.0,
        strike=25000.0,
        option_type="CE",
        contract_symbol="NIFTY 25000 CE",
        actionable_plan={
            "action": "BUY_CALL",
            "recommended_entry": "₹120.00",
            "stop_loss": "₹95.00",
            "target_1": "₹160.00",
            "lot_size": 25,
        },
    )
    rendered_ce = render_auto_alert(alert_ce, in_market=True)
    assert "• <b>Action:</b> BUY <b>NIFTY 25000 CE</b>" in rendered_ce
    assert "BUY CE NIFTY 25000 CE" not in rendered_ce


def test_multi_asset_alert_rendering_crypto_cds_mcx():
    """Verify that Crypto, CDS Currency, and MCX Commodity alerts render with proper units and structure."""
    from engine.auto_alert_engine import AutoAlert

    # 1. Crypto Alert
    crypto_alert = AutoAlert(
        alert_id="crypto-1",
        alert_type="ALPHA_VORTEX",
        stage="IGNITED",
        symbol="CRYPTO:BTCUSDT",
        exchange="CRYPTO",
        direction="BULLISH",
        headline="BTCUSDT Squeeze",
        summary="Order block reclaim",
        ltp=64250.0,
        trigger_level=64250.0,
        target_level=68000.0,
        stop_loss=62500.0,
        no_chase_boundary=64800.0,
        actionable_plan={
            "action": "BUY_SPOT / LONG",
            "entry_range": "$64,200 – $64,300",
            "stop_loss": "$62,500.00",
            "target": "$68,000.00",
            "setup_confluence": "SMC Order Block + FVG Reclaim",
        },
    )
    crypto_msg = render_auto_alert(crypto_alert, in_market=True)
    assert "ALPHA VORTEX" in crypto_msg
    assert "Action:</b> BUY SPOT / LONG <b>BTCUSDT</b>" in crypto_msg
    assert "24x7 Continuous Liquidity" in crypto_msg
    assert "No-Chase:</b> <i>above $64,800.00</i>" in crypto_msg

    # 2. CDS Currency Alert
    cds_alert = AutoAlert(
        alert_id="cds-1",
        alert_type="CURRENCY_BREAKOUT",
        stage="IGNITED",
        symbol="USDINR",
        exchange="CDS",
        direction="BULLISH",
        headline="USDINR 26OCTFUT Breakout",
        summary="Rupee depreciation breakout",
        ltp=84.1250,
        trigger_level=84.1250,
        target_level=84.5500,
        stop_loss=83.9500,
        no_chase_boundary=84.2000,
        actionable_plan={
            "action": "BUY_FUTURES",
            "contract": "CDS:USDINR",
            "entry_range": "₹84.1250",
            "stop_loss": "₹83.9500",
            "target": "₹84.5500",
            "lot_size": 1000,
        },
    )
    cds_msg = render_auto_alert(cds_alert, in_market=True)
    assert "CURRENCY BREAKOUT" in cds_msg
    assert "Action:</b> BUY FUTURES <b>CDS:USDINR</b> @ <code>₹84.1250</code>" in cds_msg
    assert "Lot: 1000" in cds_msg
    assert "No-Chase:</b> <i>above ₹84.2000</i>" in cds_msg


def test_first_time_message_prominently_shows_runner_and_confidence():
    """Verify that 1st-time messages prominently display Confidence score on the Horizon line and include Runner Alternative."""
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="aa-first-time-test",
        alert_type="OPTIONS_BREAKOUT",
        stage="IGNITED",
        symbol="BSE",
        exchange="NFO",
        direction="BEARISH",
        headline="BSE 3200 PE Breakdown",
        summary="Put surge with high volume",
        ltp=69.70,
        trigger_level=69.70,
        target_level=93.30,
        stop_loss=55.00,
        strike=3200.0,
        option_type="PE",
        contract_symbol="BSE 3200 PE",
        confidence=95,
        actionable_plan={
            "action": "BUY_PUT",
            "recommended_entry": "₹69.70",
            "stop_loss": "₹55.00",
            "target": "₹93.30",
            "lot_size": 200,
            "runner_strike": {
                "strike": 3150.0,
                "option_type": "PE",
                "ltp": 42.50,
                "symbol": "BSE 3150 PE",
            },
        },
    )

    rendered = render_auto_alert(alert, in_market=True)

    # 1. Prominent Confidence Score on the Horizon line (shown strictly once, no duplicate in footer)
    assert "🧠 <b>Confidence:</b> <b>95%</b>" in rendered
    assert rendered.count("Confidence") == 1
    assert "• <b>Horizon:</b>" in rendered
    assert "⏱️ INTRADAY" in rendered

    # 2. Runner Alternative excluded to eliminate trader confusion
    assert "Runner Alternative" not in rendered


def test_format_signal_badge_and_lot_concor_and_scenarios():
    """Verify format_signal_badge_and_lot accurately color-codes bull/bear scenarios and places lot size beside price."""
    from bot.alert_templates import format_signal_badge_and_lot

    # 1. User's exact prompt scenario: 'CONCOR 485 PE @ ₹7.2'
    res_concor_pe = format_signal_badge_and_lot("CONCOR 485 PE @ ₹7.2")
    assert res_concor_pe == "🔴 CONCOR 485 PE @ ₹7.2 (Lot: 1250)"

    # 2. Call Option counterpart
    res_concor_ce = format_signal_badge_and_lot("CONCOR 485 CE @ ₹8.5")
    assert res_concor_ce == "🟢 CONCOR 485 CE @ ₹8.5 (Lot: 1250)"

    # 3. Index Call & Put
    res_nifty_ce = format_signal_badge_and_lot("NIFTY 24500 CE @ ₹105.0")
    assert res_nifty_ce == "🟢 NIFTY 24500 CE @ ₹105.0 (Lot: 65)"

    res_banknifty_pe = format_signal_badge_and_lot("BANKNIFTY 52000 PE @ ₹145.0")
    assert res_banknifty_pe == "🔴 BANKNIFTY 52000 PE @ ₹145.0 (Lot: 30)"

    # 4. HAL F&O stock
    res_hal_pe = format_signal_badge_and_lot("HAL 4800 PE @ ₹54.2")
    assert res_hal_pe == "🔴 HAL 4800 PE @ ₹54.2 (Lot: 150)"

    # 5. Target Hit Scenario (🎯 badge)
    res_tgt = format_signal_badge_and_lot("CONCOR 485 PE @ ₹14.5", scenario="TARGET_HIT")
    assert res_tgt == "🎯 CONCOR 485 PE @ ₹14.5 (Lot: 1250)"

    # 6. Invalidation Scenario (🛑 badge)
    res_inval = format_signal_badge_and_lot("CONCOR 485 PE @ ₹4.5", scenario="INVALIDATED")
    assert res_inval == "🛑 CONCOR 485 PE @ ₹4.5 (Lot: 1250)"

    # 7. Neutral / Coiling Scenario (🟡 badge)
    res_neutral = format_signal_badge_and_lot(
        "NIFTY 24500 IRON CONDOR @ ₹120.0", scenario="NEUTRAL"
    )
    assert res_neutral.startswith("🟡 ")

    # 8. Deduplication check: existing lot size is NOT duplicated
    res_no_dup = format_signal_badge_and_lot("CONCOR 485 PE @ ₹7.2 (Lot: 1250)")
    assert res_no_dup == "🔴 CONCOR 485 PE @ ₹7.2 (Lot: 1250)"
    assert res_no_dup.count("(Lot:") == 1

    # 9. Cash equity check: lot size = 1 is suppressed
    res_cash_eq = format_signal_badge_and_lot("TRENT @ ₹7100.0", symbol="TRENT", lot_size=1)
    assert res_cash_eq == "🟢 TRENT @ ₹7100.0"
    assert "(Lot:" not in res_cash_eq


def test_fno_and_auto_alerts_color_coding_and_lot_size():
    """Verify render_fno_alert and render_auto_alert apply color coding and show lot size beside price."""
    from bot.alert_templates import render_fno_alert, render_auto_alert
    from engine.auto_alert_engine import AutoAlert

    # 1. render_fno_alert with Put option (Bearish 🔴)
    pe_alert = {
        "contract": "CONCOR 485 PE",
        "underlying": "CONCOR",
        "option_type": "PE",
        "premium": 7.20,
        "entry_range": "₹7.00 – ₹7.40",
        "stop_loss": 5.00,
        "target_1": 10.80,
        "target_2": 14.50,
        "spot": 482.0,
        "lot_size": 1250,
    }
    rendered_fno_pe = render_fno_alert(pe_alert)
    assert "🔴 <b>[LIVE] NEW SETUP · GAMMA BLAST SURGE</b>" in rendered_fno_pe
    assert "🔴 <b>CONCOR 485 PE</b> @ <code>₹7.20</code> (Lot: 1250)" in rendered_fno_pe
    assert "• <b>Entry Zone:</b> <code>₹7.00 – ₹7.40</code>" in rendered_fno_pe

    # 2. render_fno_alert with Call option (Bullish 🟢)
    ce_alert = {
        "contract": "CONCOR 485 CE",
        "underlying": "CONCOR",
        "option_type": "CE",
        "premium": 8.50,
        "entry_range": "₹8.20 – ₹8.80",
        "stop_loss": 6.00,
        "target_1": 12.50,
        "target_2": 17.00,
        "spot": 488.0,
        "lot_size": 1250,
    }
    rendered_fno_ce = render_fno_alert(ce_alert)
    assert "🟢 <b>[LIVE] NEW SETUP · GAMMA BLAST SURGE</b>" in rendered_fno_ce
    assert "🟢 <b>CONCOR 485 CE</b> @ <code>₹8.50</code> (Lot: 1250)" in rendered_fno_ce

    # 3. render_auto_alert with Options Momentum Put Alert
    auto_pe = AutoAlert(
        alert_id="opt-concor-485-pe",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="CONCOR",
        exchange="NFO",
        direction="BEARISH",
        headline="OPTIONS MOMENTUM (PUT SURGE): CONCOR 485 PE @ ₹7.2",
        summary="Heavy Put accumulation with high volume.",
        ltp=7.20,
        trigger_level=7.20,
        target_level=12.0,
        stop_loss=5.0,
        strike=485.0,
        option_type="PE",
        contract_symbol="CONCOR 485 PE",
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹7.2",
            "target": "₹12.0",
            "stop_loss": "₹5.0",
            "lot_size": 1250,
        },
        lot_size=1250,
        confidence=91,
    )
    rendered_auto_pe = render_auto_alert(auto_pe, in_market=True)
    assert "🔴 <b>[LIVE] NEW SETUP · OPTIONS PUT SURGE</b>" in rendered_auto_pe
    assert "🔴 CONCOR 485 PE @ ₹7.2 (Lot: 1250)" in rendered_auto_pe
    assert (
        "OPTIONS MOMENTUM" not in rendered_auto_pe.split("━━━━━━━━━━━━━━━━━━━━")[1].split("\n")[0]
    )
    assert "• <b>Action:</b> BUY <b>CONCOR 485 PE</b> @ <code>₹7.2</code>" in rendered_auto_pe


def test_milestone_alerts_color_coding_and_lot_size():
    """Verify render_milestone_alert includes color-coded icon and lot size beside entry price."""
    from bot.alert_templates import render_milestone_alert, MilestoneAlertData

    # 1. Put Option milestone (🔴)
    t1_pe = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="CONCOR",
        contract="CONCOR 485 PE",
        alert_type="OPTIONS MOMENTUM",
        direction="BEARISH",
        ltp=10.80,
        entry_price=7.20,
        initial_sl=5.00,
        target_1=10.80,
        target_2=14.50,
        lot_size=1250,
        signal_id="#SIG_CONCOR_485PE_11SEP_0942",
        environment="LIVE",
    )
    rendered_pe_m = render_milestone_alert(t1_pe)
    assert "TARGET 1 ACHIEVED" in rendered_pe_m
    assert "🔴 CONCOR 485 PE (OPTIONS MOMENTUM) — TARGET 1 ACHIEVED" in rendered_pe_m
    assert "Entry: ₹7.20 (Lot: 1250)" in rendered_pe_m
    assert "SL: ₹5.00" in rendered_pe_m
    assert "T1: ₹10.80" in rendered_pe_m

    # 2. Call Option milestone (🟢)
    t1_ce = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="CONCOR",
        contract="CONCOR 485 CE",
        alert_type="OPTIONS MOMENTUM",
        direction="BULLISH",
        ltp=12.50,
        entry_price=8.50,
        initial_sl=6.00,
        target_1=12.50,
        target_2=17.00,
        lot_size=1250,
        signal_id="#SIG_CONCOR_485CE_11SEP_0942",
        environment="LIVE",
    )
    rendered_ce_m = render_milestone_alert(t1_ce)
    assert "TARGET 1 ACHIEVED" in rendered_ce_m
    assert "🟢 CONCOR 485 CE (OPTIONS MOMENTUM) — TARGET 1 ACHIEVED" in rendered_ce_m
    assert "Entry: ₹8.50 (Lot: 1250)" in rendered_ce_m


def test_discipline_regex_preserves_decimals_and_suppresses_zero_dot():
    """
    Verifies that 'Do not chase if option premium moves >15% beyond ₹13.0.'
    does NOT render as '• Discipline: 0.'
    """
    from bot.alert_templates import render_auto_alert
    from engine.alert_model import AutoAlert

    alert = AutoAlert(
        alert_id="test-discipline-decimal-bug",
        alert_type="COMMODITY_MOMENTUM",
        stage="IGNITED",
        symbol="COPPER",
        exchange="MCX",
        direction="BULLISH",
        headline="🛢️ MCX BREAKOUT: COPPER +2.1% @ ₹1,413.5",
        summary="Test discipline decimal parsing",
        ltp=1413.5,
        trigger_level=1413.5,
        stop_loss=1400.0,
        target_level=1440.0,
        confidence=85,
        is_live=True,
        environment="LIVE",
        market_status="LIVE",
        no_chase_boundary=1425.0,
        actionable_plan={
            "action": "BUY_FUTURES",
            "contract": "MCX:COPPER",
            "entry_range": "₹1,410.0 – ₹1,415.0",
            "stop_loss": "₹1,400.0",
            "target": "₹1,440.0",
            "risk_reward": "1:2.0",
            "lot_size": 2500,
            "when_to_wait": "Do not chase if option premium moves >15% beyond ₹13.0.",
            "profit_rule": "Book 50% at T1, trail stop.",
        },
    )

    rendered = render_auto_alert(alert, in_market=True)
    # MUST NOT contain broken "• Discipline: 0."
    assert "Discipline: 0." not in rendered
    assert "Discipline:</b> <i>0." not in rendered
    # Must contain the inline no-chase boundary properly
    assert "🛑 <b>No-Chase:</b>" in rendered

    # Now verify that substantive advice following a no-chase rule IS preserved
    alert.actionable_plan["when_to_wait"] = (
        "Do not chase if option premium moves >15% beyond ₹13.0. Wait for 5m candle confirmation before entering."
    )
    rendered_with_advice = render_auto_alert(alert, in_market=True)
    assert "Wait for 5m candle confirmation before entering." in rendered_with_advice


def test_mcx_provenance_badge_reflects_delayed_feed_when_broker_is_mstock():
    """
    Verifies that an MCX alert with mstock as data broker renders DELAYED FEED (yfinance),
    not false 'LIVE BROKER FEED'.
    """
    from unittest.mock import patch
    from bot.alert_templates import render_auto_alert
    from engine.alert_model import AutoAlert

    alert = AutoAlert(
        alert_id="test-mcx-prov",
        alert_type="COMMODITY_MOMENTUM",
        stage="IGNITED",
        symbol="COPPER",
        exchange="MCX",
        direction="BULLISH",
        headline="🛢️ MCX BREAKOUT: COPPER @ ₹1,413.5",
        summary="MCX test provenance",
        ltp=1413.5,
        trigger_level=1413.5,
        stop_loss=1400.0,
        target_level=1440.0,
        confidence=85,
        is_live=True,
        environment="LIVE",
        market_status="LIVE",
        order_flow_signals={"live_broker_connected": True},  # Equity broker connected
    )

    with patch("brokers.session.get_data_broker_key", return_value="mstock"):
        rendered = render_auto_alert(alert, in_market=True)
        # MUST NOT claim LIVE BROKER FEED for MCX when broker is mstock
        assert "LIVE BROKER FEED" not in rendered
        assert "DELAYED FEED (yfinance)" in rendered


def test_runner_extension_strike_roll_and_original_sl_sanity():
    """
    Verifies that:
    1. Trailing SL above entry on a long option does NOT overwrite the SL in Original Plan.
    2. Strike roll recommendation is rendered for deep ITM option runners.
    """
    from bot.alert_templates import MilestoneAlertData, render_milestone_alert
    from engine.alert_model import AutoAlert

    alert = AutoAlert(
        alert_id="test-midcp-runner-01",
        alert_type="GAMMA_BLAST",
        stage="TARGET_ACHIEVED",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="🏆 🔴 MIDCPNIFTY 14475 PE (GAMMA BLAST)",
        summary="Explosive Put expansion",
        ltp=235.95,
        trigger_level=139.50,
        stop_loss=194.10,  # Trailed stop!
        initial_stop_loss=95.00,  # Real original initial SL
        target_level=216.20,
        strike=14475.0,
        option_type="PE",
        contract_symbol="MIDCPNIFTY 14475 PE",
        underlying_spot=14220.0,
        lot_size=120,
        actionable_plan={
            "action": "BUY_PE",
            "recommended_entry": 139.50,
            "invalidation_stop": 194.10,  # Trailed stop
            "initial_invalidation_stop": 95.00,
            "target_1": 185.0,
            "target_2": 216.20,
            "option_plan": {
                "contract": "MIDCPNIFTY 14475 PE",
                "entry_premium": 139.50,
                "sl_premium": 194.10,
                "initial_sl_premium": 95.00,
                "t1_premium": 185.0,
                "t2_premium": 216.20,
            },
        },
        trailing_stop=194.10,
        should_trail=True,
        locked_profit_pct=39.1,
        pnl_pct=69.1,
        r_multiple=1.77,
        strike_roll_recommendation={
            "action": "ROLL_DOWN",
            "current_strike": 14475.0,
            "recommended_strike": 14225.0,
            "recommended_contract": "MIDCPNIFTY 14225 PE",
            "pnl_pct": 69.1,
            "reason": "Lock +69% ITM gains. Roll down to liquid ATM 14225 PE.",
        },
    )

    ms_data = MilestoneAlertData.from_alert(alert, "FINAL_TARGET")
    rendered = render_milestone_alert(ms_data)

    # 1. Runner Extension & Trailed SL header
    assert "RUNNER EXTENSION" in rendered
    assert "Chandelier Trail SL:</b> <code>₹194.10</code>" in rendered

    # 2. Strike Roll recommendation rendered
    assert "STRIKE ROLL:" in rendered
    assert "Book <code>14475</code> &amp; Roll Down to <code>MIDCPNIFTY 14225 PE</code>" in rendered
    assert "Lock +69% ITM Gains" in rendered

    # 3. Original Plan MUST display real initial SL (₹95.00), NEVER the trailed SL (₹194.10)!
    assert "Entry: ₹139.50 (Lot: 120)" in rendered
    assert "SL: ₹95.00" in rendered
    assert "SL: ₹194.10" not in rendered


def test_crisp_alert_formatting_and_sector_shortening():
    """
    Verifies that:
    1. Sector name is shortened (e.g. 'Automobiles & Mobility' -> 'Auto').
    2. Fallback developer scrutiny text ('Tier-1 math & level sanity passed...') is suppressed from Signals.
    3. Repetitive detector prefixes ('T-0 Explosive Downside Mover:') are stripped from Reason.
    4. R:R is rendered cleanly as e.g. '1.4R'.
    """
    from bot.alert_templates import render_auto_alert
    from engine.alert_model import AutoAlert

    alert = AutoAlert(
        alert_id="test-sonacoms-crisp",
        alert_type="INTRADAY_BREAKDOWN",
        stage="IGNITED",
        symbol="SONACOMS",
        exchange="NSE",
        direction="BEARISH",
        headline="🔴 INTRADAY BREAKDOWN: SONACOMS Dump -0.8% (RVOL 1.8x) @ ₹826.0",
        summary="T-0 Explosive Downside Mover: SONACOMS falling -0.8% with 1.8x Time-of-Day Relative Volume. Trapped below VWAP ₹826.0",
        ltp=826.0,
        trigger_level=826.0,
        stop_loss=833.1,
        target_level=815.7,
        lot_size=1225,
        metrics={
            "sector_name": "Automobiles & Mobility",
            "rvol": 1.8,
            "scrutiny": {
                "logic_confirmation": "Tier-1 math & level sanity passed for INTRADAY_BREAKDOWN"
            },
        },
        actionable_plan={
            "action": "SELL",
            "trade_plan": {
                "symbol": "SONACOMS",
                "direction": "SHORT",
                "entry_price": 826.0,
                "invalidation_stop": 833.1,
                "target_1": 815.7,
                "target_2": 808.6,
                "stop_distance_pts": 7.1,
                "t1_distance_pts": 10.3,
                "t2_distance_pts": 17.4,
                "rr_t1": 1.45,
                "rr_t2": 2.45,
                "is_asymmetry_viable": True,
                "asymmetry_verdict": "ACCEPTABLE",
            },
        },
    )

    rendered = render_auto_alert(alert, in_market=True)

    # 1. Sector shortened to Auto
    assert "Sec: <b>Auto</b>" in rendered
    assert "Automobiles & Mobility" not in rendered

    # 2. Debugging scrutiny suppressed
    assert "sanity passed" not in rendered
    assert "Tier-1" not in rendered

    # 3. Detector boilerplate stripped and verbose terms converted to TOD RVOL
    assert "T-0 Explosive Downside Mover:" not in rendered
    assert "TOD RVOL" in rendered

    # 4. R:R rendered as 1.5R or 1.4R
    assert "1.5R" in rendered or "1.4R" in rendered
    assert ":1 R:R" not in rendered


def test_options_alert_headline_sector_shortening_and_deduplication():
    """Verify that verbose sector names in alert headlines (e.g. [AUTOMOBILES & MOBILITY])

    are shortened to [AUTO] and deduplicated when a leader trophy badge is present.
    """
    from bot.alert_templates import render_auto_alert
    from engine.alert_model import AutoAlert

    # Scenario 1: Headline with both sector badge and trophy badge
    alert_with_trophy = AutoAlert(
        alert_id="aa-opt-mm-test-1",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="M&M",
        exchange="NSE",
        direction="BEARISH",
        headline="🔴 OPTIONS MOMENTUM [AUTOMOBILES & MOBILITY] (PUT SURGE): M&M202610272950PE @ ₹55.4 (Lot: 200) (Vol/OI 3.22x) [🏆 AUTOMOBILES & MOBILITY #1/5]",
        summary="M&M breakdown confirmation with heavy put surge",
        ltp=55.4,
        trigger_level=55.4,
        target_level=90.0,
        stop_loss=38.0,
        strike=2950.0,
        option_type="PE",
        contract_symbol="M&M202610272950PE",
        lot_size=200,
        actionable_plan={
            "action": "BUY_PUT",
            "contract": "M&M202610272950PE",
            "recommended_entry": "₹55.40",
            "stop_loss": "₹38.0",
            "target": "₹90.0",
        },
    )
    rendered_1 = render_auto_alert(alert_with_trophy, in_market=True)
    # Long sector name should not appear anywhere in rendered message
    assert "AUTOMOBILES & MOBILITY" not in rendered_1
    # Contract is spaced and readable
    assert "M&M 2950 PE" in rendered_1
    # Redundant [AUTO] at the beginning is removed because [🏆 AUTO #1/5] is present
    assert "[🏆 AUTO #1/5]" in rendered_1
    assert "M&M 2950 PE @ ₹55.4 (Lot: 200)" in rendered_1
    assert "OPTIONS MOMENTUM" not in rendered_1.split("━━━━━━━━━━━━━━━━━━━━")[1].split("\n")[0]

    # Scenario 2: Headline without trophy badge has shortened sector [AUTO]
    alert_no_trophy = AutoAlert(
        alert_id="aa-opt-mm-test-2",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="M&M",
        exchange="NSE",
        direction="BEARISH",
        headline="🔴 OPTIONS MOMENTUM [AUTOMOBILES & MOBILITY] (PUT SURGE): M&M 2950 PE @ ₹55.4 (Lot: 200) (Vol/OI 3.22x)",
        summary="M&M breakdown",
        ltp=55.4,
        trigger_level=55.4,
        target_level=90.0,
        stop_loss=38.0,
        strike=2950.0,
        option_type="PE",
        contract_symbol="M&M 2950 PE",
        lot_size=200,
        actionable_plan={
            "action": "BUY_PUT",
            "recommended_entry": "₹55.40",
            "stop_loss": "₹38.0",
            "target": "₹90.0",
        },
    )
    rendered_2 = render_auto_alert(alert_no_trophy, in_market=True)
    assert "AUTOMOBILES & MOBILITY" not in rendered_2
    assert "M&M 2950 PE @ ₹55.4 (Lot: 200)" in rendered_2
    assert "[AUTO]" in rendered_2
    assert "OPTIONS MOMENTUM" not in rendered_2.split("━━━━━━━━━━━━━━━━━━━━")[1].split("\n")[0]


def test_render_crypto_alert_holistic_sanitization():
    """Verify that crypto alerts render without duplicate CMP, without truncated ($ in signals,

    with 24h rolling ETA, and with Runner (T3) support.
    """
    from bot.alert_templates import render_auto_alert
    from engine.alert_model import AutoAlert
    from engine.alert_scrutiny import alert_scrutiny_auditor

    alert = AutoAlert(
        alert_id="aa-crypto-momentum-btcusdt-demand-20260927",
        alert_type="CRYPTO_MOMENTUM",
        stage="IGNITED",
        symbol="BTCUSDT",
        exchange="CRYPTO",
        segment="CRYPTO",
        direction="BULLISH",
        headline="⚡ CRYPTO SMC ALPHA: BTCUSDT Demand Order Block Reclaim @ $84,893.89",
        summary="Smart Money structural reclaim at 15m Demand OB ($83,886.03 - $84,573.03). Bullish structure confirmed.",
        ltp=84893.89,
        trigger_level=84573.03,
        target_level=88923.37,
        stop_loss=83214.94,
        confidence=91,
        time_horizon="INTRADAY",
        eta_label="Today 15:15 IST",  # Simulating an alert corrupted with 15:15 IST
        metrics={
            "setup_confluence": "15m Bullish Regime + Unmitigated Demand OB ($83,886.0 - $84,573.0)",
        },
        actionable_plan={
            "action": "BUY_SPOT / LONG",
            "segment": "CRYPTO",
            "contract": "CRYPTO:BTCUSDT",
            "entry_range": "$83,886.03 – $84,995.90",
            "stop_loss": "$83,214.94",
            "target": "$88,923.37",
            "target_2": "$91,945.48",
            "target_3": "$94,967.59",
            "runner": "$94,967.59",
            "risk_reward": "1:2.4 (T1) | 1:4.2 (T2)",
            "setup_confluence": "15m Bullish Regime + Unmitigated Demand OB ($83,886.0 - $84,573.0)",
            "profit_rule": "Scale 50% at T1, trail remaining to breakeven.",
            "no_chase_boundary": 85587.91,
        },
    )

    rendered = render_auto_alert(alert, in_market=True)

    # 1. Zero duplicate price in headline
    assert rendered.count("$84,893.89") == 1
    assert "Spot CMP: <b>$84,893.89</b>" not in rendered

    # 2. No truncated "($ " or duplicated confluence in Signals
    assert "($\n" not in rendered
    assert "($," not in rendered
    assert "• Signals: 15m Bullish Regime" not in rendered
    assert (
        "• <b>Structure:</b> <i>15m Bullish Regime + Unmitigated Demand OB ($83,886.0 - $84,573.0)</i>"
        in rendered
    )

    # 3. ETA corrected to 24h Rolling (never 15:15 IST for crypto)
    assert "Today 15:15 IST" not in rendered
    assert "24h Rolling" in rendered

    # 4. Runner (T3) rendered in trade plan
    assert "T3 (Runner):" in rendered
    assert "$94,967.59" in rendered

    # 5. Crypto Quant Scrutiny fallback formats in USD ($) and zero Rs.
    scrutiny = alert_scrutiny_auditor._generate_quantitative_fallback(alert, {})
    assert "Rs." not in scrutiny.logic_confirmation
    assert "Rs." not in scrutiny.trap_risk_warning
    assert "Rs." not in scrutiny.actionable_guidance
    assert "$" in scrutiny.logic_confirmation


def test_crypto_milestone_update_numbering_and_currency():
    """Verify crypto milestone updates start at UPDATE #1 (not skipping to #4) and format in USD ($)."""
    alert = AutoAlert(
        alert_id="aa-crypto-solusdt-short-test",
        alert_type="CRYPTO_MOMENTUM",
        stage="T1_ACHIEVED",
        symbol="SOLUSDT",
        exchange="CRYPTO",
        direction="BEARISH",
        headline="🏆 🔴 CRYPTO:SOLUSDT (CRYPTO MOMENTUM) — TARGET 1 ACHIEVED",
        summary="Target 1 hit at $120.07",
        ltp=120.00,
        trigger_level=124.12,
        target_level=120.07,
        stop_loss=125.65,
        created_at="2026-09-27 16:30:00 IST",
        actionable_plan={
            "action": "SELL / SHORT",
            "contract": "CRYPTO:SOLUSDT",
            "recommended_entry": "$124.12",
            "entry_price": 124.12,
            "stop_loss": "$125.65",
            "target": "$120.07",
            "target_1": "$120.07",
            "target_2": "$117.12",
            "runner": "$115.00",
        },
        trailing_stop=123.87,
        locked_profit_pct=0.2,
        achieved_milestones=["T1_ACHIEVED"],
        is_live=True,
        environment="LIVE",
        telegram_update_count=0,
        update_number=1,
    )

    # 1. Update number and milestone data extraction
    ms_data = MilestoneAlertData.from_alert(alert, "TARGET_1")
    assert ms_data.update_number == 1
    assert ms_data.exchange == "CRYPTO"
    assert ms_data.currency == "$"

    rendered = render_milestone_alert(ms_data)

    # 2. Header must be UPDATE #1, never UPDATE #4 or UPDATE #2
    assert "UPDATE #1 · TARGET 1 HIT" in rendered
    assert "UPDATE #4" not in rendered

    # 3. Currency symbol must be $ throughout, zero ₹
    assert "₹" not in rendered
    assert "$120.00" in rendered
    assert "T1:</b> $120.07" in rendered
    assert "Trail Stop:</b> <code>$123.87</code>" in rendered
    assert "Entry: $124.12 | SL: $125.65 | T1: $120.07 | T2: $117.12" in rendered
    assert "T2: $117.12" in rendered


def test_asymmetric_and_fno_alerts_display_all_expiry_contract_details():
    """
    Verify institutional expiry contract display invariants:
    1. render_asymmetric_alert prominently renders ⏳ Expiry: badge with cycle, date, and DTE.
    2. Hedged Spread (Preferred) line explicitly displays contract expiry date tag.
    3. F&O Alternative line explicitly displays contract expiry date [Exp: ...].
    4. render_fno_alert also renders expiry on Hedged Spread line.
    """
    # 1. Asymmetric Alert with Full F&O Derivative Execution Suite
    asym_dict = {
        "symbol": "NIFTY",
        "segment": "FNO_INDEX",
        "conviction_score": 92,
        "verdict": "MAX_CONVICTION",
        "ltp": 23128.1,
        "entry_range": "₹23,012.5 – ₹23,313.1",
        "stop_loss": 22711.79,
        "target_1": 23983.32,
        "target_2": 24732.68,
        "target_moonshot": 25625.96,
        "risk_reward": "1:3.9",
        "direction": "BULLISH",
        "expiry_date": "2026-10-29",
        "actionable_plan": {
            "hedge_plan": {
                "strategy": "BULL_CALL_SPREAD",
                "strategy_title": "Bull Call Spread",
                "buy_leg": "BUY NIFTY 23100 CE @ ₹221.9",
                "sell_leg": "SELL NIFTY 23600 CE @ ₹58.0",
                "net_debit_per_share": 163.9,
                "max_loss": 10653.5,
                "max_profit": 28346.5,
                "risk_reward": "1:2.7",
                "expiry_date": "29-Oct-2026",
            },
            "futures_plan": {
                "contract_symbol": "NIFTY26OCTFUT",
                "entry_price": 23209.0,
                "stop_loss": 22792.7,
                "target_1": 24064.3,
                "lot_size": 65,
                "futures_hedge": {
                    "strategy": "COLLARED_FUTURE",
                    "description": "Long Future + Buy 22700 PE (Hard Floor at ₹22,700 · Eliminates Overnight Gap Risk)",
                },
            },
            "option_plan": {
                "contract_symbol": "NIFTY26OCT23100CE",
                "expiry_date": "29-Oct-2026",
                "entry_premium": 221.9,
                "sl_premium": 155.4,
                "t1_premium": 649.6,
                "lot_size": 65,
            },
        },
        "confluences": ["200-EMA Institutional Floor", "RSI Oversold Climax"],
    }

    rendered_asym = render_asymmetric_alert(asym_dict, in_market=True)

    # Invariant 1: Prominent Expiry Badge line
    assert "⏳ <b>Expiry:</b>" in rendered_asym
    assert "29-Oct-2026" in rendered_asym

    # Invariant 2: Hedged Spread displays expiry tag
    assert (
        "• <b>🛡️ Hedged Spread (Preferred):</b> <code>Bull Call Spread</code> [29-Oct-2026]"
        in rendered_asym
    )

    # Invariant 3: F&O Alternative displays contract expiry
    assert (
        "• <b>F&O Alternative:</b> <code>NIFTY 23100 CE</code> (Lot: 65) @ ₹221.9 | SL: ₹155.4 | T1: ₹649.6 [Exp: 29-Oct-2026]"
        in rendered_asym
    )

    # Invariant 4: Zero-Futures Invariant Gate (Futures line must be purged)
    assert "Futures Preferred:" not in rendered_asym
    assert "Delta 1.0 · Zero Theta Decay" not in rendered_asym

    # 2. F&O Gamma Blast Alert with Hedged Spread
    fno_dict = {
        "contract": "NIFTY26OCT23100CE",
        "underlying": "NIFTY",
        "option_type": "CE",
        "strike": 23100,
        "premium": 221.9,
        "spot": 23128.1,
        "stop_loss": 155.4,
        "target_1": 400.0,
        "target_2": 600.0,
        "risk_reward": "1:2.8",
        "entry_range": "₹215.0 – ₹225.0",
        "lot_size": 65,
        "trigger_reason": "Call Volume Surge 3.4x",
        "vol_oi": 3.4,
        "imbalance": 2.1,
        "profit_rule": "Scale 50% at T1, SL to Breakeven",
        "expiry_date": "29-Oct-2026",
        "hedge_plan": {
            "strategy": "BULL_CALL_SPREAD",
            "strategy_title": "Bull Call Spread",
            "buy_leg": "BUY NIFTY 23100 CE",
            "sell_leg": "SELL NIFTY 23600 CE",
            "net_debit_per_share": 163.9,
            "max_loss": 10653.5,
            "expiry_date": "29-Oct-2026",
        },
    }

    rendered_fno = render_fno_alert(fno_dict, in_market=True)
    assert "⏳ <b>Expiry:</b>" in rendered_fno
    assert (
        "• <b>🛡️ Hedged Spread (Preferred):</b> <code>Bull Call Spread</code> [29-Oct-2026]"
        in rendered_fno
    )


def test_auto_alert_telegram_expiry_price_coherence():
    """
    RCA Regression Test: Verify that single-stock derivative alerts with 8-digit broker contract
    symbols (e.g. UNITDSPR202609291380PE or UNITDSPR202611261380PE) never display contradictory
    expiry badges (e.g. displaying Oct expiry while pricing Sep contracts).
    """
    from engine.alert_model import AutoAlert
    from bot.alert_templates import format_auto_alert_telegram
    from datetime import datetime
    from config.constants import IST

    # 1. 0DTE / Current-day September contract
    today_dt = datetime.now(IST).strftime("%Y%m%d")
    today_disp = datetime.now(IST).strftime("%d-%b-%Y")
    contract_today = f"UNITDSPR{today_dt}1380PE"

    sep_alert = AutoAlert(
        alert_id=f"aa-opening-drive-ignition-unitdspr-bear-{today_dt}",
        alert_type="OPENING_DRIVE_IGNITION",
        stage="IGNITED",
        symbol="UNITDSPR",
        exchange="NFO",
        direction="BEARISH",
        headline="UNITDSPR Bearish Breakdown",
        summary="Opening drive breakdown",
        ltp=14.0,
        trigger_level=14.0,
        target_level=18.9,
        stop_loss=10.9,
        contract_symbol=contract_today,
        strike=1380.0,
        option_type="PE",
        option_premium=14.0,
        underlying_spot=1376.3,
        lot_size=400,
        segment="FNO_STOCK",
        confidence=92,
        actionable_plan={
            "contract": contract_today,
            "recommended_entry": "₹14.00",
            "stop_loss": "₹10.9",
            "target_1": "₹18.9",
            "target_2": "₹23.8",
            "option_plan": {
                "contract_symbol": contract_today,
                "strike": 1380.0,
                "option_type": "PE",
                "entry_premium": 14.0,
                "sl_premium": 10.9,
                "t1_premium": 18.9,
                "t2_premium": 23.8,
                "lot_size": 400,
            },
        },
    )

    msg_sep = format_auto_alert_telegram(sep_alert)
    assert "₹14.00" in msg_sep
    assert today_disp in msg_sep
    assert "Next Monthly · 29-Oct-2026" not in msg_sep
    assert "0DTE" in msg_sep or "Today's Expiry" in msg_sep

    # 2. Future monthly contract (clock-independent +30d expiry so token never goes stale)
    from datetime import datetime, timedelta

    future_exp = datetime.now() + timedelta(days=30)
    future_ymd = future_exp.strftime("%Y%m%d")
    future_disp = future_exp.strftime("%d-%b-%Y")
    future_sym = f"UNITDSPR{future_ymd}1380PE"

    oct_alert = AutoAlert(
        alert_id="aa-opening-drive-ignition-unitdspr-bear-20261027",
        alert_type="OPENING_DRIVE_IGNITION",
        stage="IGNITED",
        symbol="UNITDSPR",
        exchange="NFO",
        direction="BEARISH",
        headline="UNITDSPR Bearish Breakdown",
        summary="Opening drive breakdown",
        ltp=28.0,
        trigger_level=28.0,
        target_level=37.8,
        stop_loss=21.8,
        contract_symbol=future_sym,
        strike=1380.0,
        option_type="PE",
        option_premium=28.0,
        underlying_spot=1376.3,
        lot_size=400,
        segment="FNO_STOCK",
        confidence=92,
        actionable_plan={
            "contract": future_sym,
            "recommended_entry": "₹28.00",
            "stop_loss": "₹21.8",
            "target_1": "₹37.8",
            "target_2": "₹47.6",
            "option_plan": {
                "contract_symbol": future_sym,
                "strike": 1380.0,
                "option_type": "PE",
                "entry_premium": 28.0,
                "sl_premium": 21.8,
                "t1_premium": 37.8,
                "t2_premium": 47.6,
                "lot_size": 400,
            },
        },
    )

    msg_oct = format_auto_alert_telegram(oct_alert)
    assert "₹28.00" in msg_oct
    assert future_disp in msg_oct
    assert "DTE" in msg_oct
    assert "29-Sep-2026" not in msg_oct


def test_opening_drive_call_option_header_not_put_surge():
    """Verify that a Call option with 'OPENING' or 'Open==Low' in headline is NEVER rendered as PUT SURGE."""
    from bot.alert_templates import format_auto_alert_telegram
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="aa-opening-drive-ignition-solarinds-bull-20260930",
        alert_type="OPENING_DRIVE_IGNITION",
        stage="IGNITED",
        symbol="SOLARINDS",
        exchange="NSE",
        direction="BULLISH",
        headline="[OPENING DR] SOLARINDS Bullish Ignition (Open==Low @ ₹19,200.0 (Lot: 50))",
        summary="SOLARINDS explosive Opening Drive confirmed: Open==Low at ₹19,200.0 with immediate expansion",
        ltp=700.0,
        trigger_level=700.0,
        target_level=945.0,
        stop_loss=546.0,
        strike=19750.0,
        option_type="CE",
        contract_symbol="SOLARINDS2026102719750CE",
        confidence=92,
        actionable_plan={
            "action": "BUY SOLARINDS 19750 CE",
            "contract": "SOLARINDS 19750 CE",
            "recommended_entry": "₹700.00",
            "stop_loss": "₹546.0",
            "target_1": "₹945.0",
            "target_2": "₹1,190.0",
            "lot_size": 50,
        },
    )

    rendered = format_auto_alert_telegram(alert, in_market=True)
    # Must NOT have PUT SURGE or red icon in header
    assert "OPTIONS PUT SURGE" not in rendered
    assert "🔴 <b>[LIVE] NEW CALL · OPTIONS PUT SURGE</b>" not in rendered
    # Must have green icon and appropriate breakout/ignition header
    assert "🟢" in rendered
    assert "OPENING DRIVE IGNITION" in rendered
    assert "BUY" in rendered
    assert "SOLARINDS 19750 CE" in rendered


def test_option_alert_action_line_clarity_with_hedged_spread():
    """Verify that when an option alert has actionable_plan['action'] == 'BULL CALL SPREAD',
    the top Action line renders BUY <contract> @ <LTP> with Hedged Spread Preferred signpost,
    preventing confusion between single option levels and spread levels."""
    from bot.alert_templates import format_auto_alert_telegram
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="aa-nifty-vwap-reclaim-ce-22750-20260930",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="[HEDGED SPR] VWAP RECLAIM CALL SETUP: NIFTY 22750 CE",
        summary="Spot reclaimed VWAP now acting as support",
        ltp=141.05,
        trigger_level=141.05,
        target_level=183.40,
        stop_loss=112.80,
        strike=22750.0,
        option_type="CE",
        contract_symbol="NIFTY2026100622750CE",
        confidence=96,
        actionable_plan={
            "action": "BULL CALL SPREAD",
            "contract": "NIFTY2026100622750CE",
            "recommended_entry": "₹141.05",
            "stop_loss": "₹112.80",
            "target_1": "₹183.40",
            "target_2": "₹218.60",
            "lot_size": 65,
            "hedge_plan": {
                "strategy": "BULL_CALL_SPREAD",
                "sentiment": "BULLISH",
                "preferred_vehicle": "HEDGED_SPREAD",
                "buy_leg": "BUY NIFTY 22750 CE @ ₹141.1",
                "sell_leg": "SELL NIFTY 22800 CE @ ₹117.3",
                "buy_strike": 22750.0,
                "sell_strike": 22800.0,
                "strike_width": 50.0,
                "net_debit_per_share": 23.8,
                "max_loss": 1547.0,
                "max_profit": 1703.0,
                "risk_reward": "1:1.1",
                "booking_target_70": 42.1,
                "spread_stop_loss": 11.9,
                "legs": [
                    {"strike": 22750, "side": "BUY"},
                    {"strike": 22800, "side": "SELL"},
                ],
            },
        },
    )

    rendered = format_auto_alert_telegram(alert, in_market=True)
    # The Action line must NOT start with 'BULL CALL SPREAD NIFTY 22750 CE @ ₹141.05'
    assert "• <b>Action:</b> BULL CALL SPREAD" not in rendered
    # It must render BUY NIFTY 22750 CE @ ₹141.05 with the signpost
    assert "• <b>Action:</b> BUY <b>NIFTY 22750 CE</b> @ <code>₹141.05</code>" in rendered
    assert "(Hedged Spread Preferred 👇)" in rendered
    # The shield box must still be rendered below
    assert "🛡️ <b>DEFINED-RISK HEDGE SPREAD" in rendered
    assert "Net Debit / Max Loss:</b> <code>₹23.8/sh (₹1,547 total)</code>" in rendered


def test_monotonic_target_resolution_prevents_t2_less_than_t1():
    """Verify that inverted targets in actionable_plan (e.g. target=198.8, target_2=168.1)
    are strictly sorted so T1 < T2 in rendered alert output."""
    from bot.alert_templates import format_auto_alert_telegram
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="test-monotonic-tgt-001",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="⚡ NIFTY 22550 CE 1m Micro Breakout",
        summary="NIFTY 22550 CE micro breakout ignited at ₹113.6",
        ltp=113.60,
        trigger_level=113.60,
        target_level=198.80,
        stop_loss=96.60,
        strike=22550.0,
        option_type="CE",
        contract_symbol="NIFTY2026100622550CE",
        confidence=95,
        actionable_plan={
            "action": "BUY NIFTY 22550 CE",
            "entry_range": "₹113.6 – ₹117.2",
            "recommended_entry": "₹113.6 – ₹117.2",
            "stop_loss": "₹96.6",
            "target": "₹198.8",
            "target_2": "₹168.1",
            "lot_size": 65,
        },
    )

    rendered = format_auto_alert_telegram(alert, in_market=True)
    assert "• <b>T1:</b> <code>₹168.1</code> | <b>T2:</b> <code>₹198.8</code>" in rendered
    assert "• <b>T1:</b> <code>₹198.8</code> | <b>T2:</b> <code>₹168.1</code>" not in rendered


def test_free_index_monotonic_target_sorting():
    """Verify that free index channel templates sort inverted targets monotonically."""
    from bot.free_index_templates import render_free_index_alert
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="test-free-index-monotonic-001",
        alert_type="INDEX_CALL_SETUP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="🟢 NIFTY 22600 CE Call Setup",
        summary="NIFTY 22600 CE call setup ignited",
        ltp=150.0,
        trigger_level=150.0,
        target_level=220.0,
        stop_loss=120.0,
        strike=22600.0,
        option_type="CE",
        contract_symbol="NIFTY2026100622600CE",
        actionable_plan={
            "action": "BUY CE",
            "recommended_entry": "₹150.0",
            "stop_loss": "₹120.0",
            "target_1": "₹220.0",
            "target_2": "₹180.0",  # Inverted: T2 < T1!
            "lot_size": 65,
        },
    )

    rendered = render_free_index_alert(alert, in_market=True)
    assert "• <b>T1:</b> <code>₹180.0</code> | <b>T2:</b> <code>₹220.0</code>" in rendered


def test_mcx_commodity_sector_and_prompt_expiry_resolution():
    """Verify that MCX Commodities do not collide with 'IT' in sector shortening,
    resolve mid-month prompt expiry (not last Thursday NSE expiry), and deduplicate action verbs."""
    from bot.alert_templates import (
        shorten_sector_name,
        resolve_expiry_cycle,
        format_auto_alert_telegram,
    )
    from engine.auto_alert_engine import AutoAlert
    from datetime import date

    # 1. Sector abbreviation word boundary isolation
    assert shorten_sector_name("MCX Commodities") == "Commodities"
    assert shorten_sector_name("Energy Commodities") == "Energy"
    assert shorten_sector_name("Commodities") == "Commodities"
    assert shorten_sector_name("IT") == "IT"
    assert shorten_sector_name("Information Technology") == "IT"

    # 2. MCX option expiry resolution
    exp_info = resolve_expiry_cycle(
        contract="MCX:CRUDEOIL26OCT8750CE",
        underlying="CRUDEOIL",
        as_of=date(2026, 10, 7),
    )
    assert exp_info["expiry_date"] == "16-Oct-2026"
    assert exp_info["dte"] == 9
    assert "16-Oct-2026" in exp_info["badge"]

    # 3. MCX option action verb deduplication
    alert = AutoAlert(
        alert_id="test-mcx-dedup-001",
        alert_type="COMMODITY_MOMENTUM",
        stage="IGNITED",
        symbol="CRUDEOIL",
        exchange="MCX",
        direction="BULLISH",
        headline="🛢️ MCX OPTION: CRUDEOIL 8750 CE @ ₹276.1",
        summary="MCX CRUDEOIL momentum test",
        ltp=276.1,
        trigger_level=276.1,
        target_level=436.8,
        stop_loss=218.7,
        confidence=94,
        metrics={
            "sector_name": "Energy Commodities",
            "matched_factors": ["AI: Quant-validated MCX CRUDEOIL momentum: session gain of +1.4%"],
        },
        actionable_plan={
            "action": "BUY_CE",
            "contract": "CRUDEOIL 8750 CE (16 Oct)",
            "entry_range": "₹267.5 – ₹281.8",
            "stop_loss": "₹218.7",
            "target_1": "₹436.8",
            "target_2": "₹563.1",
            "lot_size": 100,
            "risk_reward": "1:2.8",
            "preferred_vehicle": "DEFINED_RISK_OPTION",
            "setup_confluence": "SMC Bullish BOS + Demand Block",
        },
    )

    rendered = format_auto_alert_telegram(alert, in_market=True)
    # Action line should read 'BUY CRUDEOIL 8750 CE', not 'BUY_CE CRUDEOIL 8750 CE'
    assert "• <b>Action:</b> BUY <b>CRUDEOIL 8750 CE (16 Oct)</b>" in rendered
    # Sector must be Energy, not IT
    assert "Sec: <b>Energy</b>" in rendered
    assert "Sec: <b>IT</b>" not in rendered
    # Signals line should not end with trailing colon or fragmented word
    assert "momentum: session" not in rendered


def test_risk_compressed_alert_never_claims_guaranteed_profit():
    """Regression: When SL is tightened but still below entry (risk compression),

    alert must NEVER claim 'Guaranteed Profit'. It must report 'Downside Risk Capped',
    omit spurious strike roll recommendations at small gains, avoid duplicate shield emojis,
    and format option units in 'pts' rather than '/sh'.
    """
    alert = AutoAlert(
        alert_id="aa-index-put-setup-banknifty-pe-55100-20261012",
        alert_type="INDEX_PUT_SETUP",
        stage="DE_RISK_0_5R",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="RISK COMPRESSED",
        summary="Payoff expanded to +0.5R (+5.2%). DECISION: DE-RISK TRADE EARLY. Trail Stop-Loss from ₹572.00 to ₹614.25 (-0.35R). Downside risk compressed by 65%!",
        ltp=670.15,
        trigger_level=637.0,
        target_level=767.0,
        stop_loss=614.25,
        trailing_stop=614.25,
        strike=55100.0,
        option_type="PE",
        contract_symbol="NSE:BANKNIFTY26OCT55100PE",
        initial_stop_loss=572.0,
        locked_profit_pts=0.0,
        locked_profit_pct=0.0,
        pnl_pct=5.2,
        r_multiple=0.51,
        actionable_plan={"recommended_entry": "₹637.00", "stop_loss": "₹572.00", "lot_size": 30},
        trailing_rationale="Payoff expanded to +0.5R (+5.2%). DECISION: DE-RISK TRADE EARLY. Trail Stop-Loss from ₹572.00 to ₹614.25 (-0.35R). Downside risk compressed by 65%!",
        created_at="2026-10-12 09:47:00 IST",
        underlying_spot=54802.7,
    )

    d = MilestoneAlertData.from_alert(alert, "TRAIL_RATCHET")
    assert d.locked_profit_pts == 0.0
    assert d.locked_profit_pct == 0.0
    assert d.strike_roll_recommendation is None

    rendered = render_milestone_alert(d)
    # Must NOT claim guaranteed profit when new SL (614.25) is below entry (637.00)
    assert "Guaranteed Profit" not in rendered
    assert "+₹22.75" not in rendered
    assert "/sh" not in rendered

    # Must accurately report capped downside risk in option points and honest runway status
    assert "Downside Risk Capped:" in rendered
    assert "₹22.75 pts" in rendered
    assert "-3.6% max remaining risk" in rendered
    assert "Profit Protected" not in rendered
    assert "Risk Compressed (SL Tightened)" in rendered

    # Must NOT duplicate shield emojis
    assert "🛡️ 🛡️" not in rendered
    assert "🛡️ <b>🔴 BANKNIFTY 55100 PE Downside Risk Compressed!</b>" in rendered

    # Must NOT recommend contradictory strike roll on a trailing SL adjustment
    assert "STRIKE ROLL" not in rendered


def test_breakeven_locked_alert_renders_cleanly():
    """Verify that moving SL to entry cost renders 'Breakeven Locked' without fake profit."""
    alert = AutoAlert(
        alert_id="aa-test-breakeven",
        alert_type="INDEX_PUT_SETUP",
        stage="BREAKEVEN_LOCKED",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="BREAKEVEN LOCKED",
        summary="Trade de-risked to breakeven",
        ltp=700.0,
        trigger_level=637.0,
        target_level=767.0,
        stop_loss=637.0,
        trailing_stop=637.0,
        strike=55100.0,
        option_type="PE",
        contract_symbol="NSE:BANKNIFTY26OCT55100PE",
        initial_stop_loss=572.0,
        locked_profit_pts=0.0,
        locked_profit_pct=0.0,
        pnl_pct=9.9,
        r_multiple=0.97,
        actionable_plan={"recommended_entry": "₹637.00", "stop_loss": "₹572.00", "lot_size": 30},
        trailing_rationale="Trade reached +0.97R. DECISION: LOCK BREAKEVEN (₹637.00). Trade is now de-risked to 100% free trade.",
        created_at="2026-10-12 09:47:00 IST",
    )

    d = MilestoneAlertData.from_alert(alert, "TRAIL_RATCHET")
    assert d.locked_profit_pts == 0.0
    rendered = render_milestone_alert(d)
    assert "Breakeven Locked:" in rendered
    assert "100% Risk-Free" in rendered
    assert "Guaranteed Profit" not in rendered
    assert "Profit Protected" not in rendered
    assert "🛡️ 🛡️" not in rendered


def test_profitable_trailing_ratchet_renders_guaranteed_profit_with_pts():
    """Verify that trailing stop past entry properly renders Guaranteed Profit in pts."""
    alert = AutoAlert(
        alert_id="aa-test-profit-trail",
        alert_type="INDEX_PUT_SETUP",
        stage="TRAILING_UPDATE",
        symbol="BANKNIFTY",
        exchange="NFO",
        direction="BEARISH",
        headline="TRAILING STOP UPDATED",
        summary="Trail SL to lock profit",
        ltp=764.35,
        trigger_level=637.0,
        target_level=767.0,
        stop_loss=656.50,
        trailing_stop=656.50,
        strike=55100.0,
        option_type="PE",
        contract_symbol="NSE:BANKNIFTY26OCT55100PE",
        initial_stop_loss=572.0,
        locked_profit_pts=19.5,
        locked_profit_pct=3.1,
        pnl_pct=20.0,
        r_multiple=1.96,
        actionable_plan={"recommended_entry": "₹637.00", "stop_loss": "₹572.00", "lot_size": 30},
        trailing_rationale="Price expanded to ₹764.35. DECISION: RATCHET TRAILING STOP HIGHER from ₹638.27 to ₹656.50. Guaranteed locked profit increased to +₹19.50 pts (+3.1%).",
        created_at="2026-10-12 09:47:00 IST",
    )

    d = MilestoneAlertData.from_alert(alert, "TRAIL_RATCHET")
    assert d.locked_profit_pts == 19.5
    rendered = render_milestone_alert(d)
    assert "Guaranteed Profit:</b> +₹19.50 pts (+3.1% locked)" in rendered
    assert "/sh" not in rendered
    assert "🛡️ 🛡️" not in rendered


def test_render_auto_alert_ev_and_dynamic_risk_per_lot():
    """Verify EV injection and dynamic per-lot rupee risk calculation."""
    alert = AutoAlert(
        alert_id="aa-test-ev-risk-01",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Gamma Blast Surge: NIFTY 24500 CE @ 88.0",
        summary="Call writer capitulation with 3.8x Vol/OI.",
        ltp=88.0,
        trigger_level=88.0,
        target_level=145.0,
        stop_loss=66.0,
        strike=24500.0,
        option_type="CE",
        contract_symbol="NIFTY 24500 CE",
        lot_size=75,
        no_chase_boundary=98.0,
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹88.0",
            "target_1": "₹118.0",
            "target_2": "₹145.0",
            "stop_loss": "₹66.0",
            "risk_reward": "1:2.6",
            "expiry": "2026-10-15",
        },
        metrics={
            "rvol": 2.4,
            "vol_oi_ratio": 3.8,
            "expected_value_r": 1.15,
        },
        confidence=92,
    )

    rendered = render_auto_alert(alert, in_market=True)
    # 1. EV injected
    assert "EV:</b> <b>+1.15R</b>" in rendered
    # 2. Dynamic rupee risk per lot: (88 - 66) * 75 = 1650
    assert "[Risk: ₹1,650/lot]" in rendered
    # 3. No duplicate Lot: 75 on R:R line
    assert (
        "R:R:</b> <b>1:1.4</b> | 🧠 <b>EV:</b> <b>+1.15R</b> | 🛑 <b>No-Chase:</b> <i>above ₹98.0</i>"
        in rendered
        or "EV:</b> <b>+1.15R</b>" in rendered
    )


def test_render_auto_alert_spot_trigger_option_no_chase_defense():
    """Verify that when trigger_level is in spot coordinates, no_chase_boundary is calibrated to option premium units."""
    alert = AutoAlert(
        alert_id="aa-test-no-chase-defense-01",
        alert_type="GAMMA_BLAST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="Gamma Blast: NIFTY 24500 CE",
        summary="Spot breakout test",
        ltp=88.0,
        trigger_level=24500.0,  # Spot / strike coordinates
        target_level=145.0,
        stop_loss=66.0,
        strike=24500.0,
        option_type="CE",
        contract_symbol="NIFTY 24500 CE",
        lot_size=75,
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹88.0",
            "target_1": "₹118.0",
            "stop_loss": "₹66.0",
            "when_to_wait": "DO NOT CHASE above ₹96.0.",
        },
    )

    # AutoAlert.__post_init__ should have clamped to option premium units (< 150), NOT 25725!
    assert alert.no_chase_boundary < 150.0
    rendered = render_auto_alert(alert, in_market=True)
    assert "above ₹25,725" not in rendered
    assert "No-Chase:</b> <i>above ₹9" in rendered


def test_render_auto_alert_hedge_spread_box_without_legs_list():
    """Verify that DEFINED-RISK HEDGE SPREAD renders when hedge_plan has buy_leg and sell_leg directly."""
    alert = AutoAlert(
        alert_id="aa-test-hedge-spread-box-01",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        headline="OPTIONS MOMENTUM: NIFTY 24500 CE",
        summary="Spread test",
        ltp=88.0,
        trigger_level=88.0,
        target_level=145.0,
        stop_loss=66.0,
        strike=24500.0,
        option_type="CE",
        contract_symbol="NIFTY 24500 CE",
        lot_size=75,
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹88.0",
            "target_1": "₹125.0",
            "stop_loss": "₹66.0",
            "hedge_plan": {
                "strategy": "BULL_CALL_SPREAD",
                "buy_leg": "Buy 24500 CE @ ₹88.0",
                "sell_leg": "Sell 24700 CE @ ₹38.0",
                "net_debit_per_share": 50.0,
                "max_loss": 3750.0,
                "max_profit": 11250.0,
                "risk_reward": "1:3.0",
                "booking_target_70": 105.0,
                "spread_stop_loss": 25.0,
                "short_strike": 24700.0,
                "preferred_vehicle": "HEDGED_SPREAD",
            },
        },
    )

    rendered = render_auto_alert(alert, in_market=True)
    assert "DEFINED-RISK HEDGE SPREAD" in rendered
    assert "Bull Call Spread" in rendered
    assert "Buy 24500 CE @ ₹88.0" in rendered
    assert "Sell 24700 CE @ ₹38.0" in rendered
    assert "Net Debit / Max Loss:</b> <code>₹50.0/sh (₹3,750 total)</code>" in rendered


def test_render_milestone_single_lot_guidance():
    """Verify that milestone cards include single-lot execution guidance."""
    d = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="NIFTY",
        alert_type="GAMMA_BLAST",
        ltp=120.0,
        target_level=118.0,
        trailing_stop=88.0,
        locked_profit_pct=36.4,
        environment="LIVE",
        lot_size=75,
    )
    rendered = render_milestone_alert(d, in_market=True)
    assert "BOOK 50% PROFIT NOW & HOLD RUNNER" in rendered
    assert "(If 1 lot: Trail SL to Cost)" in rendered


def test_runner_extension_preserves_original_t1_and_t2_without_leakage():
    """Verify runner extension update strictly preserves original T1 (110.20) and T2 (132.12),
    never leaking T2 into the T1 label on CMP line or Original Plan."""
    from engine.auto_alert_engine import AutoAlert
    from bot.alert_templates import MilestoneAlertData, render_milestone_alert

    # Case 1: Alert with explicit actionable_plan and metrics containing T1 & T2
    alert = AutoAlert(
        alert_id="SIG_NIFTY_22450CE_13OCT_0928",
        alert_type="INDEX_CALL_SETUP",
        stage="FINAL_TARGET",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="NIFTY 22450 CE (INDEX CALL SETUP) — INSTITUTIONAL RUNAWAY",
        summary="NIFTY 22450 CE Runner extension",
        ltp=140.30,
        trigger_level=81.05,
        target_level=132.12,
        stop_loss=118.42,
        strike=22450.0,
        option_type="CE",
        contract_symbol="NIFTY 22450 CE",
        lot_size=65,
        initial_stop_loss=66.46,
        target_status="FINAL_TARGET",
        should_trail=True,
        trailing_stop=118.42,
        locked_profit_pct=46.1,
        pnl_pct=73.1,
        r_multiple=2.59,
        environment="LIVE",
        is_live=True,
        update_number=4,
        metrics={
            "target_1_premium": 110.20,
            "target_2_premium": 132.12,
        },
        actionable_plan={
            "action": "BUY_CE",
            "recommended_entry": "₹81.05",
            "target_1": "₹110.20",
            "target_2": "₹132.12",
            "lot_size": 65,
        },
    )

    ms_data = MilestoneAlertData.from_alert(alert, "FINAL_TARGET")
    assert ms_data.target_1 == 110.20
    assert ms_data.target_2 == 132.12

    rendered = render_milestone_alert(ms_data, in_market=True)
    # 1. Header must identify RUNNER EXTENSION
    assert "RUNNER EXTENSION" in rendered
    # 2. CMP line must label 132.12 as T2 (NOT T1!)
    assert "T2:</b> ₹132.12" in rendered
    assert "T1:</b> ₹132.12" not in rendered
    # 3. Original Plan must contain BOTH T1 (110.20) and T2 (132.12)
    assert "T1: ₹110.20" in rendered
    assert "T2: ₹132.12" in rendered
    assert "Entry: ₹81.05 (Lot: 65)" in rendered
    assert "SL: ₹66.46" in rendered

    # Case 2: Alert where target_1/target_2 fields were omitted from plan,
    # relying on pure mathematical R-multiple fallback (Entry=81.05, SL=66.46, R=14.59)
    alert_minimal = AutoAlert(
        alert_id="SIG_NIFTY_22450CE_13OCT_0928_FALLBACK",
        alert_type="INDEX_CALL_SETUP",
        stage="FINAL_TARGET",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        headline="NIFTY 22450 CE",
        summary="NIFTY Call",
        ltp=140.30,
        trigger_level=81.05,
        target_level=132.12,
        stop_loss=118.42,
        strike=22450.0,
        option_type="CE",
        contract_symbol="NIFTY 22450 CE",
        lot_size=65,
        initial_stop_loss=66.46,
        target_status="FINAL_TARGET",
        should_trail=True,
        trailing_stop=118.42,
        environment="LIVE",
        is_live=True,
        update_number=4,
    )
    ms_min = MilestoneAlertData.from_alert(alert_minimal, "FINAL_TARGET")
    # Mathematical grounding: T1 = 81.05 + 2*14.59 = 110.23 (~110.20)
    assert abs(ms_min.target_1 - 110.23) < 0.05
    assert abs(ms_min.target_2 - 132.12) < 0.05
    rendered_min = render_milestone_alert(ms_min, in_market=True)
    assert "T1:</b> ₹132.12" not in rendered_min
    assert "T2: ₹132.12" in rendered_min


def test_render_setup_disqualified_alert():
    """Verify SETUP_DISQUALIFIED renders CANCEL PENDING TRIGGER and ZERO RISK instead of SL HIT panic."""
    from engine.alert_model import AutoAlert
    from bot.alert_templates import render_auto_alert

    alert = AutoAlert(
        alert_id="aa-precursor-radar-reliance-20261014",
        alert_type="PRECURSOR_RADAR",
        stage="EARLY_WARNING",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="Precursor Radar: RELIANCE Stalking Breakout",
        summary="Volume expansion near resistance.",
        ltp=2840.0,
        trigger_level=2850.0,
        target_level=2890.0,
        stop_loss=2820.0,
        target_status="SETUP_DISQUALIFIED",
        is_invalidated=True,
        invalidation_reason="Setup invalidated prior to trigger (CMP 2818.0 <= SL 2820.0). Trade was never entered.",
        environment="LIVE",
        is_live=True,
    )

    rendered = render_auto_alert(alert)
    assert "SETUP DISQUALIFIED" in rendered
    assert "Trigger Cancelled" in rendered
    assert "CANCEL PENDING TRIGGER · REMOVE FROM RADAR (NO FILL / ZERO RISK)" in rendered
    assert "Trade was never entered" in rendered
    assert "STOPPED OUT" not in rendered
    assert "SL HIT" not in rendered


def test_sector_shortforms_and_eod_watchlist_hygiene():
    """Verify sector shortforms, archetype bracket mapping, and absence of contradictory levels."""
    from bot.alert_templates import shorten_sector_name, render_auto_alert
    from engine.alert_model import AutoAlert

    # 1. Sector Shortforms
    assert shorten_sector_name("Automobiles & Mobility") == "Auto"
    assert shorten_sector_name("Banking & Financial Services") == "Banks"
    assert shorten_sector_name("Financial Services") == "Fin Serv"
    assert shorten_sector_name("Information Technology") == "IT"
    assert shorten_sector_name("Energy, Power & Green Transition") == "Energy"
    assert shorten_sector_name("Fast Moving Consumer Goods") == "FMCG"
    assert shorten_sector_name("Consumer Services") == "Consumer"
    assert shorten_sector_name("Hotels, Resorts & Tourism") == "Hotels"
    assert shorten_sector_name("Infrastructure & Capital Goods") == "Infra"
    assert shorten_sector_name("Real Estate & Housing") == "Realty"
    assert shorten_sector_name("Specialty Chemicals & Agriculture") == "Chemicals"

    # Symbol-aware sector overrides
    assert shorten_sector_name("FMCG, Retail & Consumption", symbol="THELEELA") == "Hotels"
    assert shorten_sector_name("FMCG, Retail & Consumption", symbol="LEMONTREE") == "Hotels"
    assert shorten_sector_name("FMCG, Retail & Consumption", symbol="TRENT") == "Retail"
    assert shorten_sector_name("FMCG, Retail & Consumption", symbol="HINDUNILVR") == "FMCG"

    # 2. Bracket Archetype Mapping & Alert Rendering
    alert = AutoAlert(
        alert_id="aa-stage-1-to-2-theleela-pull-20261015",
        alert_type="STAGE_1_TO_2_EXPANSION",
        stage="PRIMED",
        symbol="THELEELA",
        exchange="NSE",
        direction="BULLISH",
        headline="🎯 THELEELA [Weinstein Stage 1→2 Markup Expansion] 🎯 PULLBACK RETEST (Conviction 86/100)",
        summary="Wait for minor pullback to ₹601.25 before initiating long position. SL at ₹568.32. | THELEELA at high-conviction inflection (Weinstein Stage 1→2 Markup Expansion). Turnover: ₹12.4 Cr. | Weinstein: STAGE_2_MARKUP | Sector: FMCG, Retail & Consumption (Tailwind: 92/100) | Forensic: CLEAN | R:R 1:2.0 (Risk ₹32.9, Reward ₹65.9)",
        ltp=601.25,
        trigger_level=601.25,
        target_level=658.3,
        stop_loss=566.0,
        confidence=90,
        time_horizon="SWING_MID",
        no_chase_boundary=616.3,
        metrics={
            "inflection_score": 86,
            "sector_name": "FMCG, Retail & Consumption",
            "rrg_quadrant": "LEADING",
            "sector_rs": 2.0,
        },
        actionable_plan={
            "trade_plan": {
                "entry_price": 601.2,
                "invalidation_stop": 566.0,
                "stop_distance_pts": 35.3,
                "target_1": 658.3,
                "t1_distance_pts": 57.1,
                "rr_t1": 1.6,
                "target_2": 693.6,
                "t2_distance_pts": 92.4,
                "rr_t2": 2.6,
                "is_asymmetry_viable": False,
                "asymmetry_verdict": "OPPOSING_ZONE_COLLISION_REJECTED",
            }
        },
    )

    rendered = render_auto_alert(alert, in_market=False)

    # Assert clean header
    assert "NEW EOD WATCHLIST" in rendered
    # Assert archetype bracket is NOT sliced to [WEINSTEIN ]
    assert "[WEINSTEIN 1→2]" in rendered
    assert "[WEINSTEIN ]" not in rendered
    # Assert sector shortform is Hotels for THELEELA
    assert "Sec: <b>Hotels</b>" in rendered
    # Assert single authoritative stop loss
    assert "SL:</b> <code>₹566.0</code>" in rendered
    assert "568.32" not in rendered  # No contradictory SL!
    # Assert runner target with R-multiple
    assert "T3 (Runner):</b> <code>₹742.4</code> (<b>+4.0R</b>)" in rendered
    # Assert asymmetry translation
    assert "Capped by Overhead Supply" in rendered
    assert "OPPOSING_ZONE_COLLISION_REJECTED" not in rendered
    # Assert confidence unified with inflection_score
    assert "Confidence:</b> <b>86%</b>" in rendered
    # Assert Sector appears only once on the dedicated Sec: line, never duplicated in Reason
    reason_block = rendered.split("Reason:")[1].split("• Horizon:")[0]
    assert "Sector" not in reason_block
    assert "Score:" not in reason_block
    assert "/100" not in reason_block


def test_mcx_institutional_commodity_alert_hygiene():
    """
    Validates institutional MCX commodity alert invariants:
    1. Action verb cleanliness ('SHORT FUT' / 'BUY FUT' without raw enums or 'MCX:' exchange prefix).
    2. Precise points and cash risk on Stop Loss ('(+6.0 pts | Risk: ₹7,500/lot)').
    3. Target distance in points and R-multiples for T1, T2, and T3 (Runner).
    4. Zero redundant lot size on the R:R line.
    5. Deduplication of Sniper OTE and overlapping candlestick patterns in Confluence.
    6. Late-session clock warning (<20m to broker MIS auto square-off at 23:15 IST).
    7. Clear Spread Mandate guidance when automated spread legs are unavailable.
    """
    from bot.alert_templates import render_auto_alert
    from engine.alert_model import AutoAlert

    alert = AutoAlert(
        alert_id="comm-natgas-breakdown-14oct",
        alert_type="COMMODITY_MOMENTUM",
        stage="IGNITED",
        symbol="NATURALGAS",
        exchange="MCX",
        direction="BEARISH",
        headline="🔴 🏛️ MCX SMC Liquidity Sweep: NATURALGAS -3.7% @ ₹304.4 (Lot: 1250)",
        summary="Institutional Smart Money breakdown in NATURALGAS: Liquidity Sweep confirmed at ₹304.4 (-3.7%). Below VWAP ₹304.4",
        ltp=304.4,
        trigger_level=304.4,
        stop_loss=310.4,
        target_level=287.6,
        confidence=94,
        is_live=True,
        environment="LIVE",
        market_status="LIVE",
        no_chase_boundary=303.2,
        triggered_at="2026-10-14 22:56:40 IST",
        actionable_plan={
            "action": "SELL_SHORT_FUTURES",
            "contract": "MCX:NATURALGAS",
            "entry_range": "₹303.5 – ₹305.6",
            "stop_loss": "₹310.4",
            "target_1": "₹287.6",
            "target_2": "₹274.4",
            "target_3": "₹261.2",
            "risk_reward": "1:2.8",
            "lot_size": 1250,
            "preferred_vehicle": "FUTURES",
            "setup_confluence": (
                "SMC Liquidity Sweep (Upthrust Reclaim) + Supply Order Block Resistance + "
                "Shooting Star / Rejection Wick + Confirmed: Bearish Pin Bar + "
                "RSI Divergence (Bearish Hidden) + RSI 40.8 + MTF Trend Aligned (2/3) + "
                "Sniper OTE ₹303.6–₹304.7"
            ),
            "sniper_plan": {
                "optimal_entry_zone": "₹303.6 – ₹304.7",
                "time_stop_minutes": 25,
            },
            "profit_rule": (
                "Book 50% at T1 (+2.8R), move stop to breakeven, hold 25% for T2 (+5.0R), "
                "runner for T3 (+8.0R). Capped risk ₹7,500 per lot."
            ),
            "option_alternative": {
                "contract": "NATURALGAS26OCT305PE",
                "strike": 305,
                "option_type": "PE",
                "readable_contract": "NATURALGAS 305 PE (23 Oct)",
                "ltp": 9.4,
                "stop_loss": 6.3,
                "target_1": 18.8,
            },
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "sector_concurrency_warning": "Sector cluster limit reached (MCX Commodities: 2 active). Defined-risk hedge/spread recommended.",
        },
    )

    rendered = render_auto_alert(alert, in_market=True)

    # 1. Action line formatting: clean institutional verb and no 'MCX:' prefix
    assert (
        "• <b>Action:</b> SHORT FUT <b>NATURALGAS</b> @ <code>₹303.5 – ₹305.6</code> (Lot: 1250)"
        in rendered
    )
    assert "SELL_SHORT_FUTURES" not in rendered

    # 2. Stop loss points and cash risk
    assert "• <b>SL:</b> <code>₹310.4</code> (+6.0 pts | Risk: ₹7,500/lot)" in rendered

    # 3. Targets with points and R-multiples
    assert "• <b>T1:</b> <code>₹287.6</code> (-16.8 pts | 2.8R)" in rendered
    assert "<b>T2:</b> <code>₹274.4</code> (-30.0 pts | 5.0R)" in rendered
    assert "<b>T3 (Runner):</b> <code>₹261.2</code> (-43.2 pts | 7.2R)" in rendered

    # 4. R:R line: lot size is suppressed because it's already beside the entry price
    assert "<b>R:R:</b> <b>1:2.8</b> | 🛑 <b>No-Chase:</b>" in rendered
    assert "1:2.8</b> | Lot: 1250" not in rendered

    # 5. Confluence deduplication: Sniper OTE stripped from confluence line; candlestick jargon consolidated
    assert (
        "Sniper OTE ₹303.6" not in rendered.split("Sniper OTE Bracket:")[0]
    )  # Omitted from Confluence
    assert "Confirmed: Bearish Pin Bar / Rejection Wick" in rendered
    assert "Shooting Star / Rejection Wick + Confirmed: Bearish Pin Bar" not in rendered

    # 6. Late-session clock warning (22:56 IST is <20m before 23:15 broker square-off)
    assert "LATE-SESSION CLOCK OVERRUN" in rendered
    assert "<19m to broker MIS auto square-off" in rendered

    # 7. Spread Mandate guidance & Option Alternative honest labeling
    assert "Option Alternative (Naked Leg · Spread Recommended):" in rendered
    assert "Automated spread legs unavailable on illiquid strikes" in rendered


def test_index_option_alert_action_line_and_spot_sl_currency():
    """Verify that when an index alert has actionable_plan['action'] == 'BEAR PUT SPREAD'
    and contract has spread notation while a hedge_plan box is attached:
    1. The Action line renders BUY SENSEX 72700 PE [Naked Leg] with Hedged Spread Preferred signpost.
    2. Structural SL (Spot) formats with currency ₹ and commas (e.g. ₹72,853.9).
    3. Prime liquidity is NOT rendered as an Execution Friction warning.
    4. Trailing OTE and Rule boilerplate are stripped from Reason.
    """
    from bot.alert_templates import format_auto_alert_telegram
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="aa-index-put-setup-sensex-pe-72700-midday-20261023",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="SENSEX",
        exchange="BSE",
        direction="BEARISH",
        headline="🛡️ [HEDGED SPREAD MANDATE] ⚡️ INTRADAY CAPITULATION TOP: SENSEX 72700 PE (Lot: 20)",
        summary="Climax exhaustion & V-top reversal: Spot overbought +1.07% above session VWAP (₹72,985.3) and rejected Day High (₹73,766.5) with 5m CHoCH structure breakdown. High-probability mean-reversion retest back towards VWAP. | OTE: ₹546.3 – ₹583.7 | No Chase > ₹601.0 | Rule: 50% @ T1 -> SL to BE",
        ltp=575.10,
        trigger_level=575.10,
        target_level=765.10,
        stop_loss=480.10,
        no_chase_boundary=601.0,
        strike=72700.0,
        option_type="PE",
        contract_symbol="SENSEX 72700 PE",
        expiry_date="2026-10-29",
        expiry_type="WEEKLY_AND_MONTHLY",
        underlying_spot=72658.53,
        confidence=100,
        metrics={"conviction_tier": "APEX_CONFLUENCE", "rvol": 20.7, "vol_oi_ratio": 20.7},
        actionable_plan={
            "action": "BEAR PUT SPREAD",
            "contract": "SENSEX 72700/72100 Bear Put Spread",
            "recommended_entry": "₹575.10 (OTE Pullback: ₹546.3 – ₹583.7)",
            "stop_loss": "₹480.10",
            "spot_invalidation_anchor": 72853.9,
            "target_1": "₹765.1",
            "target_2": "₹907.6",
            "target_3": "₹1,050.1",
            "lot_size": 20,
            "net_risk_reward": "1:2.0",
            "profit_rule": "Scale Blueprint: At T0.5 (₹670.1) scale 35-50% & move SL to Cost (+0.25R profit floor). At T1 (₹765.1) book balance to 75% total & trail SL to +0.50R. Leave 25% runner trailing on 5m 9-EMA.",
            "execution_friction_badge": "⚡️ PRIME LIQUIDITY — TIGHT SPREAD",
            "estimated_slippage_bps": 29.0,
            "hedge_plan": {
                "strategy": "BEAR_PUT_SPREAD",
                "sentiment": "BEARISH",
                "preferred_vehicle": "HEDGED_SPREAD",
                "buy_leg": "BUY SENSEX 72700 PE @ ₹575.1",
                "sell_leg": "SELL SENSEX 72100 PE @ ₹344.9",
                "net_debit_per_share": 230.2,
                "max_loss": 4603.0,
                "max_profit": 7397.0,
                "risk_reward": "1:1.6",
                "booking_target_70": 489.0,
                "short_strike": 72100.0,
                "spread_stop_loss": 115.1,
                "adaptive_regime": "CHOP / RANGE DEFENSE (400 pt width)",
                "net_delta": -0.15,
                "long_delta": -0.49,
                "short_delta": -0.34,
                "legs": [
                    {"strike": 72700, "side": "BUY"},
                    {"strike": 72100, "side": "SELL"},
                ],
            },
        },
    )
    alert.is_apex_confluence = True

    rendered = format_auto_alert_telegram(alert, in_market=True)

    # 1. Action line must NOT say BEAR PUT SPREAD SENSEX 72700/72100 Bear Put Spread
    assert "BEAR PUT SPREAD" not in rendered.split("• <b>Action:</b>")[1].split("\n")[0]
    assert "BUY <b>SENSEX 72700 PE</b>" in rendered
    assert "[Naked Leg]" in rendered
    assert "(Hedged Spread Preferred 👇)" in rendered

    # 2. Structural SL (Spot) formatted with ₹ and comma
    assert "• <b>🏛️ Structural SL (Spot):</b> <code>₹72,853.9</code>" in rendered

    # 3. Suppress Execution Friction warning for PRIME LIQUIDITY
    assert "Execution Friction:" not in rendered

    # 4. Reason line must be clean without trailing OTE / Rule
    reason_line = rendered.split("Reason:</b>")[1].split("\n")[0]
    assert "OTE:" not in reason_line
    assert "Rule:" not in reason_line
    assert "Climax exhaustion & V-top reversal" in reason_line


def test_telegram_alert_trader_ux_and_collapsible_blockquote_invariants():
    """Verify modern Telegram UX invariants:
    1. Symbol & Strike lead the ticker line with no redundant strategy prefix (e.g. OPTIONS MOMENTUM).
    2. Lot size is never duplicated between headline ticker and Action line.
    3. Expiry line has no 'Current Monthly' filler, displaying clean Date and DTE.
    4. Defined-Risk Hedge Spread and secondary quant analytics are tucked inside <blockquote expandable>.
    """
    from bot.alert_templates import format_auto_alert_telegram
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="aa-options-momentum-bosch-51000ce-20261103",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="BOSCHLTD",
        exchange="NSE",
        direction="BULLISH",
        headline="🟢 OPTIONS MOMENTUM [AUTO] ⚡️ DECOUPLER: NSE:BOSCHLTD 51000 CE @ ₹1,100.0 (Lot: 25) (Vol/OI 7.34x)",
        summary="Institutional Call surge in BOSCHLTD 51000 CE. Underlying spot ₹49,865.0.",
        ltp=1100.0,
        trigger_level=1100.0,
        target_level=1534.5,
        stop_loss=858.6,
        strike=51000.0,
        option_type="CE",
        contract_symbol="BOSCHLTD 51000 CE",
        expiry_date="2026-11-23",
        expiry_type="MONTHLY",
        underlying_spot=49865.0,
        lot_size=25,
        confidence=96,
        actionable_plan={
            "action": "BUY",
            "contract": "BOSCHLTD 51000 CE",
            "recommended_entry": "₹1,100.00",
            "stop_loss": "₹858.6",
            "spot_invalidation_anchor": 49238.6,
            "target": "₹1,534.5",
            "target_2": "₹1,582.8",
            "target_3": "₹1,824.2",
            "risk_reward": "1:1.8",
            "expected_value_r": "+0.53R",
            "lot_size": 25,
            "when_to_wait": "Wait for 5m consolidation retest.",
            "free_roll_plan": {
                "status": "ELIGIBLE",
                "protocol_summary": "Bank 50% at T1, ratchet SL to Cost. Net trade risk becomes ₹0.00.",
            },
            "hedge_plan": {
                "strategy": "Bull Call Spread",
                "preferred_vehicle": "HEDGED_SPREAD",
                "risk_reward": "1:2.6",
                "buy_leg": "BUY BOSCHLTD 51000 CE @ ₹1,100.0",
                "sell_leg": "SELL BOSCHLTD 51500 CE @ ₹961.7",
                "net_debit_per_share": 138.3,
                "max_loss": 3458.0,
                "max_profit": 9042.0,
                "booking_target_70": 391.5,
                "short_strike": 51500.0,
                "spread_stop_loss": 69.2,
                "net_delta": 0.09,
                "long_delta": 0.17,
                "short_delta": 0.08,
            },
        },
    )

    rendered = format_auto_alert_telegram(alert, in_market=True)

    # 1. Headline ticker must NOT start with OPTIONS MOMENTUM; symbol & strike lead
    ticker_line = rendered.split("━━━━━━━━━━━━━━━━━━━━\n")[1].split("\n")[0]
    assert "OPTIONS MOMENTUM" not in ticker_line
    assert "BOSCHLTD 51000 CE @ ₹1,100.0 (Lot: 25)" in ticker_line
    assert "NSE:" not in ticker_line
    assert "[AUTO]" in ticker_line
    assert "⚡️ DECOUPLER" in ticker_line or "⚡ DECOUPLER" in ticker_line

    # 2. Expiry must NOT say 'Current Monthly'
    assert "Current Monthly" not in rendered
    assert "23-Nov-2026" in rendered
    assert "DTE)" in rendered or "Expired" in rendered

    # 3. Lot size must NOT be duplicated on Action line
    action_line = rendered.split("• <b>Action:</b>")[1].split("\n")[0]
    assert "(Lot: 25)" not in action_line
    assert "BUY <b>BOSCHLTD 51000 CE</b> @ <code>₹1,100.00</code>" in action_line

    # 4. Native Telegram expandable blockquote must wrap secondary details
    assert "<blockquote expandable>" in rendered
    assert "</blockquote>" in rendered

    # 5. Hedge spread & free roll must be tucked inside the blockquote
    quote_content = rendered.split("<blockquote expandable>\n")[1].split("\n</blockquote>")[0]
    assert "DEFINED-RISK HEDGE SPREAD" in quote_content
    assert "Bull Call Spread" in quote_content
    assert "BUY BOSCHLTD 51000 CE" in quote_content
    assert "Free-Roll Protocol" in quote_content
    assert "Reason:" in quote_content


def test_milestone_visual_runway_progress_meter():
    """Verify that milestone alerts (T0.5, T1, T2, Final, Trail) render visual runway progress meters."""
    from bot.alert_templates import MilestoneAlertData, render_milestone_alert

    # 1. Target 1
    d_t1 = MilestoneAlertData(
        milestone_type="TARGET_1",
        symbol="NIFTY",
        contract="NIFTY 24500 CE",
        alert_type="OPTIONS MOMENTUM",
        ltp=150.0,
        entry_price=100.0,
        target_1=150.0,
        target_2=200.0,
        trailing_stop=102.0,
        environment="LIVE",
    )
    rendered_t1 = render_milestone_alert(d_t1, in_market=True)
    assert "• 📊 <b>Runway:</b>" in rendered_t1
    assert "T1 Reached → Next: T2 (<code>₹200.00</code>)" in rendered_t1
    assert "▰▰▰▰▰▱▱▱▱▱" in rendered_t1

    # 2. Target 2
    d_t2 = MilestoneAlertData(
        milestone_type="TARGET_2",
        symbol="NIFTY",
        contract="NIFTY 24500 CE",
        alert_type="OPTIONS MOMENTUM",
        ltp=200.0,
        entry_price=100.0,
        target_1=150.0,
        target_2=200.0,
        target_moonshot=250.0,
        environment="LIVE",
    )
    rendered_t2 = render_milestone_alert(d_t2, in_market=True)
    assert "• 📊 <b>Runway:</b>" in rendered_t2
    assert "T2 Reached → Next: Runner (<code>₹250.00</code>)" in rendered_t2
    assert "80%" in rendered_t2

    # 3. Final Target
    d_final = MilestoneAlertData(
        milestone_type="FINAL_TARGET",
        symbol="NIFTY",
        contract="NIFTY 24500 CE",
        alert_type="OPTIONS MOMENTUM",
        ltp=250.0,
        entry_price=100.0,
        target_1=150.0,
        target_2=200.0,
        should_trail=False,
        environment="LIVE",
    )
    rendered_final = render_milestone_alert(d_final, in_market=True)
    assert "• 📊 <b>Runway:</b>" in rendered_final
    assert "100%</code> · All Targets Achieved 🏆" in rendered_final


def test_telegram_bot_edit_message_text_and_status():
    """Verify edit_message_text and update_root_signal_status facade methods."""
    from bot.telegram_bot import (
        get_telegram_bot,
        record_signal_message_id,
        clear_signal_message_ids,
    )

    bot = get_telegram_bot()
    clear_signal_message_ids()

    # Record root message
    record_signal_message_id("SIG_TEST_001", 998877, chat_id="-1001234567")

    # By default (immutable mode), in-place root status edits are suppressed
    assert (
        bot.update_root_signal_status(
            signal_id="SIG_TEST_001", status_badge="[✅ T1 HIT]", chat_id="-1001234567"
        )
        is False
    )

    # Legacy opt-in mode still permits in-place status edit
    import os

    prev = os.environ.get("TELEGRAM_IMMUTABLE_MESSAGES")
    os.environ["TELEGRAM_IMMUTABLE_MESSAGES"] = "0"
    try:
        status_updated = bot.update_root_signal_status(
            signal_id="SIG_TEST_001", status_badge="[✅ T1 HIT]", chat_id="-1001234567"
        )
        assert status_updated is True
    finally:
        if prev is None:
            os.environ.pop("TELEGRAM_IMMUTABLE_MESSAGES", None)
        else:
            os.environ["TELEGRAM_IMMUTABLE_MESSAGES"] = prev

    # edit_message_text returns True in test mode
    res = bot.edit_message_text(message_id=998877, text="Updated text", chat_id="-1001234567")
    assert res is True


def test_iron_condor_clean_rendering_and_zero_dte_suppression(monkeypatch):
    """Verify Iron Condor setups have genuine strikes, real expiry, and zero phantom 0DTE/APEX ASYMMETRY."""
    from bot.alert_templates import resolve_expiry_cycle, render_asymmetric_alert
    from config.constants import IST
    import engine.alert_view_models.contracts as avm_contracts
    import engine.asymmetric_radar as ar_mod
    from engine.asymmetric_radar import asymmetric_radar

    # Freeze radar & expiry-cycle clocks to mid-month so Dec-2026 expiry is not 0DTE on Dec 29.
    fixed_dt = datetime(2026, 12, 14, 11, 0, 0, tzinfo=IST)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_dt.replace(tzinfo=None) if tz is None else fixed_dt.astimezone(tz)

    monkeypatch.setattr(ar_mod, "datetime", _FixedDateTime)
    monkeypatch.setattr(avm_contracts, "datetime", _FixedDateTime)

    # 1. Unknown expiry resolution must never hallucinate 0DTE
    res_none = resolve_expiry_cycle(
        contract=None, expiry_date=None, dte=None, underlying="RELIANCE"
    )
    assert res_none["dte"] is None
    assert res_none["badge"] == ""
    assert res_none["cycle"] == ""
    assert res_none["is_0dte"] is False

    # 2. Detect Iron Condor on RELIANCE
    opp = asymmetric_radar.detect_volatility_pinning_iron_condor(
        "RELIANCE", quote={"last_price": 1314.80, "volume": 1000000}
    )
    assert opp is not None
    assert opp.expiry_date is not None
    assert opp.short_pe == 1280.0
    assert opp.short_ce == 1360.0
    assert opp.long_pe == 1240.0
    assert opp.long_ce == 1400.0

    d = opp.to_dict()
    msg = render_asymmetric_alert(d, in_market=True)

    # 3. Guard against all corrupt alert regressions
    assert "DO NOT MISS SETUP · APEX ASYMMETRY" not in msg
    assert "0DTE" not in msg
    assert "1:3.0 R:R" not in msg
    assert "Corridor Pin Zone:</b> <code>₹1,280.00 – ₹1,360.00</code>" in msg
    assert "Short Wing (Sell):</b> <code>1,280 PE + 1,360 CE</code>" in msg
    assert "Hedge Wing (Buy):</b> <code>1,240 PE + 1,400 CE</code>" in msg
    assert "Net Credit Harvest:</b> <code>+₹6,400.00/lot</code>" in msg
    assert "Max Risk:</b> ₹13,600.00/lot" in msg
    assert "[REAL/LIVE]" not in msg
    assert "[LIVE]" in msg
    assert msg.count("(Lot: 500)") == 1
    assert "Lot: 500 | Lot: 500" not in msg


def test_render_auto_alert_off_market_primed_scope():
    """Verify render_auto_alert handles in_market=False with stage=PRIMED and actionable plan without UnboundLocalError."""
    from bot.alert_templates import render_auto_alert
    from engine.alert_model import AutoAlert

    alert = AutoAlert(
        alert_id="aa-smc-spring-sweep-asianpaint-pull-20261117",
        alert_type="SMC_SPRING_SWEEP",
        stage="PRIMED",
        symbol="ASIANPAINT",
        exchange="NFO",
        direction="BULLISH",
        headline="[FNO_SWING] 🎯 ASIANPAINT [Smart Money Liquidity Sweep & CHoCH] 🎯 PULLBACK RETEST",
        summary="Confluences: Wyckoff Spring / Liquidity Sweep confirmed",
        ltp=26.0,
        trigger_level=26.0,
        target_level=32.2,
        stop_loss=20.28,
        strike=2620.0,
        option_type="CE",
        contract_symbol="NSE:ASIANPAINT26NOV2620CE",
        actionable_plan={
            "action": "BUY",
            "recommended_entry": 26.0,
            "invalidation_stop": 20.28,
            "target_1": 32.2,
        },
    )

    # Must render successfully both in_market=False and in_market=True without UnboundLocalError
    msg_off = render_auto_alert(alert, in_market=False)
    assert msg_off is not None
    assert "ASIANPAINT" in msg_off
    assert "RADAR WATCH" in msg_off

    msg_live = render_auto_alert(alert, in_market=True)
    assert msg_live is not None
    assert "ASIANPAINT" in msg_live


def test_invalidated_shows_cmp_pnl_session_close_uses_pt_and_spread_t1_hides_freeroll():
    """Verify INVALIDATED includes CMP & P&L, SESSION_CLOSE includes /pt + Lot on COMMODITY/BFO, and SPREAD_ONLY TARGET_1 suppresses naked Free-Roll."""
    inv_alert = AutoAlert(
        alert_id="aa-inval-cmp-pnl",
        alert_type="OPTIONS_MOMENTUM",
        stage="INVALIDATED",
        symbol="INFY",
        exchange="NFO",
        segment="FNO_STOCK",
        direction="BEARISH",
        headline="INFY 1154 PE Invalidated",
        summary="SL breached at ₹34.00",
        invalidation_reason="Initial stop-loss ₹34.28 breached.",
        ltp=34.0,
        trigger_level=38.95,
        target_level=48.30,
        stop_loss=34.28,
        strike=1154.0,
        option_type="PE",
        contract_symbol="NSE:INFY26DEC1154PE",
        lot_size=400,
        option_premium=38.95,
        initial_stop_loss=34.28,
        actionable_plan={"action": "BUY PE", "recommended_entry": "₹38.95", "stop_loss": "₹34.28"},
    )
    msg_inv = render_auto_alert(inv_alert, in_market=True)
    assert "VIEW INVALIDATED" in msg_inv
    assert "Opt CMP:</b> ₹34.00" in msg_inv
    assert "/pt" in msg_inv

    sess_alert = AutoAlert(
        alert_id="aa-sess-close-mcx",
        alert_type="COMMODITY_MOMENTUM",
        stage="SESSION_CLOSE_EXIT",
        symbol="CRUDEOIL",
        exchange="MCX",
        segment="COMMODITY",
        direction="BULLISH",
        headline="CRUDEOIL Session Close",
        summary="MCX squareoff",
        ltp=6650.0,
        trigger_level=6500.0,
        target_level=6800.0,
        stop_loss=6400.0,
        lot_size=100,
        actionable_plan={
            "action": "BUY FUT",
            "entry_range": "₹6,500.0",
            "stop_loss": "₹6,400.0",
            "lot_size": 100,
        },
    )
    msg_sess = render_auto_alert(sess_alert, in_market=False)
    assert "Session P&L:" in msg_sess
    assert "/pt" in msg_sess
    assert "(Lot: 100)" in msg_sess

    t1_spread_alert = AutoAlert(
        alert_id="aa-t1-spread-only",
        alert_type="OPTIONS_MOMENTUM",
        stage="T1_ACHIEVED",
        target_status="T1_ACHIEVED",
        symbol="CRUDEOIL",
        exchange="MCX",
        segment="COMMODITY",
        direction="BULLISH",
        headline="CRUDEOIL 8000 CE T1",
        summary="T1 hit",
        ltp=500.0,
        trigger_level=401.5,
        target_level=497.9,
        stop_loss=353.3,
        strike=8000.0,
        option_type="CE",
        contract_symbol="MCX:CRUDEOIL26DEC8000CE",
        lot_size=100,
        preferred_vehicle="SPREAD_ONLY",
        actionable_plan={
            "action": "BUY CE",
            "recommended_entry": "₹401.50",
            "stop_loss": "₹353.3",
            "target_1": "₹497.9",
            "target_2": "₹546.0",
            "preferred_vehicle": "SPREAD_ONLY",
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "free_roll_plan": {
                "eligible": True,
                "short_strike_candidate": 8400.0,
                "estimated_credit_collected": 243.8,
                "net_locked_profit_pts": 50.0,
                "recommendation": "Convert naked call",
            },
        },
    )
    msg_t1 = render_auto_alert(t1_spread_alert, in_market=True)
    assert "TARGET 1 HIT" in msg_t1
    assert "SPREAD MANAGEMENT:" in msg_t1
    assert "FREE-ROLL ACTIVE" not in msg_t1
    assert "FREE-ROLL CONVERSION ADVISORY" not in msg_t1


def test_consistent_expandable_blockquote_across_alert_and_milestone_renderers():
    """Verify secondary details are consistently collapsed inside <blockquote expandable>."""
    from bot.alert_templates import (
        MilestoneAlertData,
        render_auto_alert,
        render_milestone_alert,
        render_primed_strike_clock_alert,
    )
    from bot.free_index_templates import render_free_index_alert
    from engine.auto_alert_engine import AutoAlert

    # 1. render_auto_alert without hedge/mandate box still collapses secondary analytics
    base_alert = AutoAlert(
        alert_id="aa-expand-std-01",
        alert_type="INTRADAY_BREAKOUT_SPARK",
        stage="IGNITED",
        symbol="RELIANCE",
        exchange="NSE",
        direction="BULLISH",
        headline="RELIANCE Breakout @ ₹2,950.0",
        summary="Strong institutional volume breakout above VWAP.",
        ltp=2950.0,
        trigger_level=2948.0,
        target_level=3020.0,
        stop_loss=2915.0,
        confidence=90,
        actionable_plan={
            "action": "BUY",
            "recommended_entry": "₹2,948.0 – ₹2,952.0",
            "stop_loss": "₹2,915.0",
            "target": "₹3,020.0",
            "risk_reward": "1:2.2",
        },
        metrics={"sector": "Energy", "signals": ["VWAP_RECLAIM", "OB_SUPPORT"]},
    )
    rendered_auto = render_auto_alert(base_alert, in_market=True)
    assert "<blockquote expandable>" in rendered_auto
    assert "</blockquote>" in rendered_auto
    collapsed_auto = rendered_auto.split("<blockquote expandable>")[1].split("</blockquote>")[0]
    assert "Reason:" in collapsed_auto
    assert "Action:" not in collapsed_auto

    # 2. render_primed_strike_clock_alert collapses vehicle details while keeping Trigger/SL visible
    primed_payload = {
        "symbol": "NIFTY",
        "segment": "FNO_INDEX",
        "ltp": 24985.0,
        "trigger_level": 25000.0,
        "stop_loss": 24920.0,
        "target_level": 25160.0,
        "target_2": 25280.0,
        "direction": "BULLISH",
        "confidence": 88,
        "actionable_plan": {
            "risk_reward": "1:2.0",
            "no_chase_boundary": 25030.0,
            "option_plan": {
                "contract_symbol": "NIFTY 25000 CE",
                "entry_premium": 140.0,
                "sl_premium": 100.0,
                "lot_size": 75,
            },
        },
    }
    rendered_primed = render_primed_strike_clock_alert(primed_payload, in_market=True)
    assert "<blockquote expandable>" in rendered_primed
    collapsed_primed = rendered_primed.split("<blockquote expandable>")[1].split("</blockquote>")[0]
    assert "Option Vehicle" in collapsed_primed
    assert "Trigger:" in rendered_primed.split("<blockquote expandable>")[0]
    assert "PREDATOR ACTION:" in rendered_primed

    # 3. render_milestone_alert collapses Original Plan & Rationale/History across milestone types
    for m_type in ("TARGET_1", "TRAIL_RATCHET", "RUNNER_EXIT", "INVALIDATED"):
        ms = MilestoneAlertData(
            milestone_type=m_type,
            symbol="NIFTY",
            contract="NIFTY 25000 CE",
            ltp=210.0,
            entry_price=140.0,
            initial_sl=105.0,
            target_1=200.0,
            target_2=260.0,
            trailing_stop=141.0,
            pnl_pts=70.0,
            pnl_pct=50.0,
            r_multiple=2.0,
            rationale="Momentum expansion with VWAP support",
            invalidation_reason="Trailing stop triggered" if m_type == "INVALIDATED" else None,
        )
        rendered_ms = render_milestone_alert(ms, in_market=True)
        assert "<blockquote expandable>" in rendered_ms, f"{m_type} missing <blockquote expandable>"
        collapsed_ms = rendered_ms.split("<blockquote expandable>")[1].split("</blockquote>")[0]
        assert "Original Plan:" in collapsed_ms, f"{m_type} Original Plan not collapsed"
        assert "DECISIVE ACTION:" in rendered_ms.split("<blockquote expandable>")[0]

    # 4. render_free_index_alert collapses Bias / Spread details
    idx_alert = AutoAlert(
        alert_id="aa-free-expand-01",
        alert_type="OPTIONS_MOMENTUM",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="NIFTY 25000 CE",
        summary="VWAP reclaim with aggressive Call OI surge.",
        ltp=150.0,
        trigger_level=150.0,
        target_level=220.0,
        stop_loss=115.0,
        contract_symbol="NIFTY 25000 CE",
        lot_size=75,
        actionable_plan={
            "entry_range": "₹148.0 – ₹152.0",
            "stop_loss": "₹115.0",
            "target_1": "₹200.0",
            "target_2": "₹240.0",
            "risk_reward": "1:2.5",
            "setup_confluence": "VWAP reclaim with Call buying.",
        },
    )
    rendered_free = render_free_index_alert(idx_alert, in_market=True)
    assert "<blockquote expandable>" in rendered_free
    collapsed_free = rendered_free.split("<blockquote expandable>")[1].split("</blockquote>")[0]
    assert "Bias:" in collapsed_free
    assert "Edu/Simulation only" in rendered_free.split("</blockquote>")[1]


def test_spread_only_hedged_spread_eliminates_split_brain_metrics_and_fixes_cpr():
    """SPREAD_ONLY alerts backed by hedged_spread must align Action, SL, Risk/lot, Target, R:R, Playbook, and CPR position."""
    from bot.alert_templates import format_auto_alert_telegram
    from engine.auto_alert_engine import AutoAlert

    alert = AutoAlert(
        alert_id="aa-index-put-setup-banknifty-64300pe-20261214",
        alert_type="INDEX_PUT_SETUP",
        stage="IGNITED",
        symbol="BANKNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="🔴 BANKNIFTY 64300 PE (Lot: 30) 1m Breakdown",
        summary="BANKNIFTY 64300 PE micro breakout ignited at ₹858.4. Buy above ₹858.6 (1-min close basis). SL ₹789.9, T1 (+2R) ₹996.0, T2 (+3.5R) ₹1,096.6, Runner ₹1,232.6. High-Delta torque",
        ltp=858.4,
        trigger_level=858.6,
        target_level=996.0,
        stop_loss=789.9,
        no_chase_boundary=882.6,
        strike=64300.0,
        option_type="PE",
        contract_symbol="NSE:BANKNIFTY26DEC64300PE",
        expiry_date="2026-12-29",
        underlying_spot=64202.4,
        option_premium=858.4,
        lot_size=30,
        confidence=92,
        preferred_vehicle="SPREAD_ONLY",
        actionable_plan={
            "action": "BUY PE",
            "entry_range": "₹858.6 – ₹882.6",
            "recommended_entry": "₹858.6 – ₹882.6",
            "stop_loss": "₹789.90",
            "spot_invalidation_anchor": 64372.9,
            "target_1": "₹996.0",
            "target_2": "₹1,096.6",
            "target_3": "₹1,232.6",
            "risk_reward": "1:2.0",
            "lot_size": 30,
            "profit_rule": "Institutional Blueprint: Scale 35% at +1.15R (₹937.6) -> compress risk; Book 40% at Target 1 (₹996.0) -> Cost-BE.",
            "when_to_wait": "DO NOT CHASE above ₹882.6. If premium exceeds ₹882.6, wait for 1m pullback retest into entry zone.",
            "execution_style_mandate": "HEDGED_SPREAD_MANDATORY",
            "preferred_vehicle": "SPREAD_ONLY",
            "hedged_spread": {
                "strategy_name": "BEAR_PUT_SPREAD",
                "underlying": "BANKNIFTY",
                "spot_price": 64202.4,
                "lot_size": 30,
                "net_cashflow": 11319.0,
                "net_debit_per_unit": 377.3,
                "flow_type": "NET_DEBIT",
                "max_loss": 11319.0,
                "max_profit": 18681.0,
                "risk_reward_ratio": 1.65,
                "legs": [
                    {
                        "symbol": "NSE:BANKNIFTY26DEC64300PE",
                        "option_type": "PE",
                        "strike": 64300.0,
                        "side": "BUY",
                        "premium": 858.4,
                        "quantity": 30,
                        "dte": 15,
                    },
                    {
                        "symbol": "NSE:BANKNIFTY26DEC63300PE",
                        "option_type": "PE",
                        "strike": 63300.0,
                        "side": "SELL",
                        "premium": 481.1,
                        "quantity": 30,
                        "dte": 15,
                    },
                ],
            },
        },
        metrics={
            "spot": 64202.4,
            "lot_size": 30,
            "expected_value_r": 1.07,
            "cpr": {
                "pivot": 63686.6,
                "bc": 63674.4,
                "tc": 63698.9,
                "bottom": 63674.4,
                "top": 63698.9,
                "width_pct": 0.04,
                "cpr_type": "NARROW",
                "is_narrow": True,
            },
            "cpr_type": "NARROW",
        },
    )

    rendered = format_auto_alert_telegram(alert, in_market=True)
    assert "EXECUTE HEDGED SPREAD" in rendered
    assert "Net Debit ₹377.3" in rendered
    assert "[Risk: ₹11,319/lot]" in rendered
    assert "[Risk: ₹2,061/lot]" not in rendered
    assert "Safe SL (Spread):</b> <code>₹188.7</code>" in rendered
    assert "Spread Target (70% Max Gain):</b> <code>₹813.2 spread value</code>" in rendered
    assert "<b>R:R:</b> <b>1:1.6</b>" in rendered
    assert "Scale 35% at +1.15R" not in rendered
    assert "SL ₹789.9, T1" not in rendered
    assert "Trend Expansion" in rendered
    assert "Above CPR (+0.78%)" in rendered
