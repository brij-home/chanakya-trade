"""Phase S3 tests: Bidirectional index directional core and delivery/lot SSOT."""

from __future__ import annotations

import logging
from datetime import datetime, time as dtime
from types import SimpleNamespace
from unittest.mock import patch

from config.constants import IST
from engine.detectors.index_directional_core import (
    check_effective_option_entry_cutoff,
    check_opening_stabilization_gate,
    check_tbt_obi_directional_gate,
    prepare_directional_index_chain,
)
from engine.dynamic_risk import resolve_segment_profile


def test_bidirectional_opening_and_cutoff_symmetry():
    log = logging.getLogger("test_s3")
    dt_early = datetime(2026, 11, 20, 9, 20, tzinfo=IST)

    # Without opening displacement, both BULLISH and BEARISH suppress before 09:25 IST
    ord_bull, v_bull = check_opening_stabilization_gate(
        clean_sym="NIFTY",
        direction="BULLISH",
        spot=24500.0,
        vwap=24510.0,
        day_open_price=24510.0,
        prev_day_high=24600.0,
        prev_day_low=24400.0,
        prev_close=24500.0,
        spot_open_escape=False,
        curr_time=dt_early.time(),
        ignore_time_gate=False,
        is_test_runner=False,
        ref_time=dt_early,
        logger=log,
    )
    ord_bear, v_bear = check_opening_stabilization_gate(
        clean_sym="NIFTY",
        direction="BEARISH",
        spot=24500.0,
        vwap=24490.0,
        day_open_price=24490.0,
        prev_day_high=24600.0,
        prev_day_low=24400.0,
        prev_close=24500.0,
        spot_open_escape=False,
        curr_time=dt_early.time(),
        ignore_time_gate=False,
        is_test_runner=False,
        ref_time=dt_early,
        logger=log,
    )
    assert ord_bull is False and ord_bear is False
    assert v_bull is not None and "09:25 IST" in v_bull
    assert v_bear is not None and "09:25 IST" in v_bear

    # With symmetric ORD escape past 09:18 IST, both directions clear
    ord_bull_esc, veto_bull_esc = check_opening_stabilization_gate(
        clean_sym="NIFTY",
        direction="BULLISH",
        spot=24700.0,
        vwap=24650.0,
        day_open_price=24550.0,
        prev_day_high=24600.0,
        prev_day_low=24400.0,
        prev_close=24500.0,
        spot_open_escape=True,
        curr_time=dt_early.time(),
        ignore_time_gate=False,
        is_test_runner=False,
        ref_time=dt_early,
        logger=log,
    )
    ord_bear_esc, veto_bear_esc = check_opening_stabilization_gate(
        clean_sym="NIFTY",
        direction="BEARISH",
        spot=24300.0,
        vwap=24350.0,
        day_open_price=24450.0,
        prev_day_high=24600.0,
        prev_day_low=24400.0,
        prev_close=24500.0,
        spot_open_escape=True,
        curr_time=dt_early.time(),
        ignore_time_gate=False,
        is_test_runner=False,
        ref_time=dt_early,
        logger=log,
    )
    assert ord_bull_esc is True and veto_bull_esc is None
    assert ord_bear_esc is True and veto_bear_esc is None

    # Effective entry cutoff obeys rule_schedule for BSE vs NSE symmetrically
    late_dt = datetime(2026, 12, 10, 15, 10, tzinfo=IST)  # non-expiry NSE -> cutoff 15:20
    exch, veto = check_effective_option_entry_cutoff(
        clean_sym="NIFTY",
        direction="BULLISH",
        now_dt=late_dt,
        curr_time=late_dt.time(),
        ignore_time_gate=False,
        is_test_runner=False,
        logger=log,
    )
    assert exch == "NSE"
    assert veto is None


def test_bidirectional_tbt_obi_and_chain_prep_symmetry():
    log = logging.getLogger("test_s3")
    with (
        patch("market.fyers_tbt_manager.fyers_tbt_manager") as mock_tbt,
        patch("market.fyers_tbt_manager.resolve_tradable_tbt_symbol", return_value="NFO:NIFTYFUT"),
    ):
        mock_tbt.is_connected = True
        mock_tbt.get_50_depth.return_value = {"status": "LIVE", "obi_50": -0.35}
        _, bull_ok = check_tbt_obi_directional_gate(
            clean_sym="NIFTY", direction="BULLISH", logger=log
        )
        _, bear_ok = check_tbt_obi_directional_gate(
            clean_sym="NIFTY", direction="BEARISH", logger=log
        )
        assert bull_ok is False
        assert bear_ok is True

    chain = [
        SimpleNamespace(
            option_type="CE",
            strike=24500.0,
            last_price=120.0,
            volume=5000,
            oi=20000,
            expiry="2026-12-03",
        ),
        SimpleNamespace(
            option_type="PE",
            strike=24500.0,
            last_price=115.0,
            volume=5000,
            oi=20000,
            expiry="2026-12-03",
        ),
    ]
    now_dt = datetime(2026, 11, 30, 10, 0, tzinfo=IST)
    prep_ce = prepare_directional_index_chain(
        underlying="NIFTY",
        clean_sym="NIFTY",
        spot=24500.0,
        chain=chain,
        opt_type="CE",
        curr_time=dtime(10, 0),
        now_dt=now_dt,
        logger=log,
    )
    prep_pe = prepare_directional_index_chain(
        underlying="NIFTY",
        clean_sym="NIFTY",
        spot=24500.0,
        chain=chain,
        opt_type="PE",
        curr_time=dtime(10, 0),
        now_dt=now_dt,
        logger=log,
    )
    assert len(prep_ce["contracts"]) == 1 and prep_ce["contracts"][0].option_type == "CE"
    assert len(prep_pe["contracts"]) == 1 and prep_pe["contracts"][0].option_type == "PE"
    assert prep_ce["step_val"] == prep_pe["step_val"] == 50.0


def test_audited_system_push_and_dynamic_risk_lot_resolver(monkeypatch):
    import bot.telegram_bot as tg

    calls = []
    monkeypatch.setattr(
        tg,
        "send_push",
        lambda msg, parse_mode="HTML", bypass_dedup=False, chat_id=None: (
            calls.append((msg, bypass_dedup, chat_id)) or True
        ),
    )
    ok = tg.dispatch_audited_system_push(
        "<b>Test</b>", channel_source="test.s3", bypass_dedup=True, chat_id="-1001"
    )
    assert ok is True
    assert len(calls) == 1
    assert calls[0] == ("<b>Test</b>", True, "-1001")

    # dynamic_risk checks canonical get_fno_lot_size first before fallback table
    with patch("market.instruments.get_fno_lot_size", return_value=75):
        seg, lot, is_fno = resolve_segment_profile("NIFTY")
        assert seg == "INDEX_DERIVATIVE"
        assert lot == 75
        assert is_fno is True
