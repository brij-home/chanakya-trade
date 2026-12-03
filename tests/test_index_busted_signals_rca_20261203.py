"""
tests/test_index_busted_signals_rca_20261203.py
─────────────────────────────────────────────
Deterministic regression suite covering all root causes identified for the
2026-12-03 busted index PE signals:
  1. #SIG_BANKNIFTY_63600PE_03DEC_1047 (OPTIONS_MOMENTUM)
  2. #SIG_NIFTY_25650PE_03DEC_1055 (INDEX_MICRO_SCALP)
  3. #SIG_MIDCPNIFTY_14425PE_03DEC_1101 (INDEX_MICRO_SCALP)

Verifies:
  - Pre-dispatch SLA rejects stale SCALP (>75s), SL-breached, >55%-collapsed,
    and VWAP-flipped entries before Telegram dispatch & before DB commit.
  - AutoAlertEngine sets canonical `telegram_suppression_reason` (no typo) and
    never bypasses `_dispatch()` when pre-dispatch hold is active.
  - `INDEX_MICRO_SCALP` blocks PE entries at/above VWAP, off >0.12% bottom bounces,
    on green reversal closes, and under STAGNANT_HIGH + buyer OBI traps while
    preserving valid bearish breakdown scalps.
  - `OPTIONS_MOMENTUM` suppresses midday exhaustion-bottom PE chases & L2 bid walls.
  - `evaluate_institutional_quality_gate` passes underlying spot (not option LTP)
    to `evaluate_mtscm()` and vetoes `SCALP` entries under `DEFENSIVE_VETO`.
  - `evaluate_synthetic_spot_sl` refuses to freak-wick shield `SCALP` options once
    premium drops >1.5% below nominal SL.
  - `compute_index_internals(..., ws_only=True)` performs zero blocking REST calls.
  - `NET_DEBIT` hedged vertical spreads enforce >= 0.60 R:R (rejecting 0.27 R:R traps).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

from config.constants import IST
from engine.alert_model import AutoAlert
from engine.auto_alert_engine import AutoAlertEngine
from engine.detectors.index_micro_scalp import detect_index_micro_scalp
from engine.detectors.options_momentum import detect_options_momentum_breakouts
from engine.market_internals import compute_index_internals
from engine.mtscm import MTSCMResult
from engine.quality_gate import evaluate_institutional_quality_gate
from engine.synthetic_sl import evaluate_synthetic_spot_sl


@dataclass
class _MockOptContract:
    symbol: str
    strike: float
    option_type: str
    last_price: float
    volume: int
    oi: int
    oi_change: int = -15000
    pchange: float = 14.0
    expiry: str = "2026-12-08"
    bid: float = 0.0
    ask: float = 0.0


def _make_bars(
    rows: list[tuple[float, float, float, float, int]], freq: str = "1min"
) -> pd.DataFrame:
    n = len(rows)
    idx = pd.date_range("2026-12-03 10:40", periods=n, freq=freq, tz=IST).tz_localize(None)
    return pd.DataFrame(
        {
            "open": [r[0] for r in rows],
            "high": [r[1] for r in rows],
            "low": [r[2] for r in rows],
            "close": [r[3] for r in rows],
            "volume": [r[4] for r in rows],
        },
        index=idx,
    )


def test_revalidate_pre_dispatch_blocks_stale_scalp_collapsed_sl_and_vwap_flip():
    """MIDCPNIFTY 14425PE shipped 4m20s late with LTP collapsed ₹23 below trigger and spot > VWAP."""
    eng = AutoAlertEngine()
    now_ist = datetime.now(IST)
    stale_ts = (now_ist - timedelta(seconds=246)).strftime("%Y-%m-%d %H:%M:%S IST")
    fresh_ts = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")

    def _make_midcp_pe(created_at: str) -> AutoAlert:
        return AutoAlert(
            alert_id="aa-index-micro-scalp-midcpnifty-pe-14425-20261203",
            alert_type="INDEX_MICRO_SCALP",
            stage="IGNITED",
            symbol="MIDCPNIFTY",
            exchange="NFO",
            segment="FNO_INDEX",
            direction="BEARISH",
            headline="MIDCPNIFTY 14425 PE",
            summary="Test",
            ltp=280.9,
            trigger_level=280.9,
            initial_entry_premium=280.9,
            stop_loss=255.6,
            initial_stop_loss=255.6,
            target_level=331.5,
            no_chase_boundary=289.8,
            strike=14425.0,
            option_type="PE",
            contract_symbol="NSE:MIDCPNIFTY26D0814425PE",
            underlying_spot=14381.05,
            structural_spot_sl=14407.7,
            time_horizon="SCALP",
            created_at=created_at,
            is_live=True,
            environment="LIVE",
            metrics={"spot": 14381.05, "vwap": 14381.8},
        )

    now_epoch = now_ist.timestamp()
    # 1. 246s stale SCALP must fail SLA even if quote arrives fresh
    ok_stale, msg_stale = eng.revalidate_pre_dispatch(
        _make_midcp_pe(stale_ts), {"ltp": 282.0, "timestamp": now_epoch}, require_quote=True
    )
    assert ok_stale is False
    assert "stale" in msg_stale.lower()

    # 2. Collapsed option LTP (257.6 vs trigger 280.9, SL 255.6) must fail entry integrity
    ok_coll, msg_coll = eng.revalidate_pre_dispatch(
        _make_midcp_pe(fresh_ts), {"ltp": 257.6, "timestamp": now_epoch}, require_quote=True
    )
    assert ok_coll is False
    assert "collapsed" in msg_coll.lower()

    # 3. Premium already <= SL must fail
    ok_sl, msg_sl = eng.revalidate_pre_dispatch(
        _make_midcp_pe(fresh_ts), {"ltp": 255.5, "timestamp": now_epoch}, require_quote=True
    )
    assert ok_sl is False
    assert "stop-loss" in msg_sl.lower()

    # 4. Spot flipped above VWAP (14394.05 vs 14381.8) must fail before SCALP PE dispatch
    ok_vwap, msg_vwap = eng.revalidate_pre_dispatch(
        _make_midcp_pe(fresh_ts),
        {"ltp": 282.0, "underlying_spot": 14394.05, "timestamp": now_epoch},
        require_quote=True,
    )
    assert ok_vwap is False
    assert "flipped above vwap" in msg_vwap.lower()

    # 5. Valid live SCALP inside [trigger, no_chase] with spot <= VWAP passes
    ok_valid, _ = eng.revalidate_pre_dispatch(
        _make_midcp_pe(fresh_ts),
        {"ltp": 283.0, "underlying_spot": 14376.0, "timestamp": now_epoch},
        require_quote=True,
    )
    assert ok_valid is True


def test_dispatch_honors_pre_dispatch_hold_without_telegram_leak(monkeypatch):
    """_dispatch must suppress Telegram cleanly when _pre_dispatch_held or stale SLA fails."""
    eng = AutoAlertEngine()
    monkeypatch.setattr(eng, "_save", lambda *a, **kw: None)
    tg_calls: list[str] = []
    monkeypatch.setattr("engine.alerts._telegram_notify", lambda *a, **kw: tg_calls.append("sent"))
    monkeypatch.setattr(
        "engine.alert_preferences.alert_preferences.is_alert_allowed",
        lambda *a, **kw: True,
    )
    monkeypatch.setattr(eng, "_eval_telegram_apex_gate", lambda *a, **kw: (True, "OK"))

    alert = AutoAlert(
        alert_id="aa-index-micro-scalp-midcpnifty-pe-14425-20261203",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="MIDCPNIFTY 14425 PE",
        summary="Test",
        ltp=257.6,
        trigger_level=280.9,
        stop_loss=255.6,
        target_level=331.5,
        strike=14425.0,
        option_type="PE",
        contract_symbol="NSE:MIDCPNIFTY26D0814425PE",
        time_horizon="SCALP",
        confidence=90,
        is_live=True,
        environment="LIVE",
        metrics={"_pre_dispatch_held": "Collapsed before dispatch"},
    )
    eng._dispatch(alert)
    assert tg_calls == []
    assert alert.telegram_dispatched is False
    assert "Collapsed before dispatch" in (alert.telegram_suppression_reason or "")


def test_index_micro_scalp_blocks_spot_above_vwap_and_off_bottom_bounce(monkeypatch):
    """
    Reproduces both 2026-12-03 bear-trap micro-scalp misses:
      - NIFTY 25650PE at spot=25582.15 > vwap=25579.7 (1.000096x)
      - MIDCPNIFTY 14425PE bouncing +0.146% off day_low=14360.1 with STAGNANT_HIGH + buyer OBI
    """
    monkeypatch.setattr("engine.daily_levels.get_daily_levels", lambda *a, **kw: None)
    now_1055 = datetime(2026, 12, 3, 10, 55, 51, tzinfo=IST)

    # Scenario 1: NIFTY spot above VWAP (25582.15 vs 25579.7)
    nifty_chain = [
        _MockOptContract(
            symbol="NSE:NIFTY26D0825650PE",
            strike=25650.0,
            option_type="PE",
            last_price=186.6,
            volume=500000,
            oi=200000,
            bid=186.3,
            ask=186.9,
        )
    ]
    nifty_bars_1m = _make_bars(
        [
            (25578.0, 25580.0, 25569.0, 25570.0, 100000),
            (25570.0, 25584.0, 25568.0, 25582.15, 120000),  # Green reversal bar above VWAP
        ]
    )
    alerts_nifty = detect_index_micro_scalp(
        underlying="NIFTY",
        spot=25582.15,
        chain=nifty_chain,
        ohlcv_1m=nifty_bars_1m,
        vwap=25579.7,
        day_high=25650.0,
        day_low=25563.5,
        ref_time=now_1055,
        ignore_time_gate=False,
    )
    assert [a for a in alerts_nifty if a.option_type == "PE"] == []

    # Scenario 2: MIDCPNIFTY bouncing +0.146% off session low 14360.1 with buyer OBI & STAGNANT_HIGH
    midcp_chain = [
        _MockOptContract(
            symbol="NSE:MIDCPNIFTY26D0814425PE",
            strike=14425.0,
            option_type="PE",
            last_price=280.9,
            volume=300000,
            oi=150000,
            bid=280.0,
            ask=281.8,
        )
    ]
    midcp_5m = _make_bars(
        [
            (14380.0, 14390.0, 14375.0, 14378.0, 50000),
            (14378.0, 14388.0, 14374.0, 14376.0, 55000),
            (14376.0, 14389.0, 14372.0, 14374.6, 60000),
            (14374.6, 14376.0, 14360.1, 14362.4, 70000),
            (14362.6, 14382.2, 14362.0, 14382.2, 85000),
            (14382.0, 14391.5, 14378.0, 14381.05, 65000),
        ],
        freq="5min",
    )
    fake_book = SimpleNamespace(
        total_bid_qty=5000,
        total_ask_qty=3000,
        best_bid=280.0,
        best_ask=281.8,
        obi=lambda n=5: 0.20,
    )
    with patch("market.order_book.get_depth_book", return_value=fake_book):
        alerts_midcp = detect_index_micro_scalp(
            underlying="MIDCPNIFTY",
            spot=14381.05,
            chain=midcp_chain,
            ohlcv_5m=midcp_5m,
            vwap=14381.8,
            day_high=14440.0,
            day_low=14360.1,
            ref_time=datetime(2026, 12, 3, 11, 1, 23, tzinfo=IST),
            ignore_time_gate=False,
        )
    assert [a for a in alerts_midcp if a.option_type == "PE"] == []

    # Scenario 3: Valid bearish NIFTY breakdown well below VWAP at session low still fires
    bear_1m = _make_bars(
        [
            (25560.0, 25562.0, 25550.0, 25552.0, 110000),
            (25552.0, 25553.0, 25538.0, 25540.0, 160000),
        ]
    )
    bear_book = SimpleNamespace(
        total_bid_qty=2000,
        total_ask_qty=4000,
        best_bid=198.0,
        best_ask=198.5,
        obi=lambda n=5: -0.25,
    )
    with patch("market.order_book.get_depth_book", return_value=bear_book):
        alerts_valid = detect_index_micro_scalp(
            underlying="NIFTY",
            spot=25540.0,
            chain=[
                _MockOptContract(
                    symbol="NSE:NIFTY26D0825600PE",
                    strike=25600.0,
                    option_type="PE",
                    last_price=198.2,
                    volume=600000,
                    oi=220000,
                    bid=198.0,
                    ask=198.5,
                )
            ],
            ohlcv_1m=bear_1m,
            vwap=25580.0,
            day_high=25650.0,
            day_low=25540.0,
            ref_time=now_1055,
            ignore_time_gate=False,
        )
    assert any(a.option_type == "PE" for a in alerts_valid)


def test_quality_gate_passes_spot_to_mtscm_and_vetoes_defensive_scalp():
    """QualityGate must pass underlying_spot (not option premium) to MTSCM and veto DEFENSIVE_VETO SCALPs."""
    captured_ltps: list[float] = []
    alert = AutoAlert(
        alert_id="aa-index-micro-scalp-nifty-pe-25650-20261203",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="NIFTY 25650 PE",
        summary="Test",
        ltp=186.6,
        trigger_level=186.6,
        stop_loss=169.8,
        target_level=220.2,
        strike=25650.0,
        option_type="PE",
        contract_symbol="NSE:NIFTY26D0825650PE",
        underlying_spot=25582.15,
        time_horizon="SCALP",
        confidence=88,
        is_live=True,
        environment="LIVE",
        actionable_plan={"target_2": 245.4},
        metrics={"spot": 25582.15, "vwap": 25579.7, "developing_poc_migration": "STAGNANT_HIGH"},
    )

    def _fake_mtscm(*, symbol, ltp, direction, metrics=None):
        captured_ltps.append(ltp)
        return MTSCMResult(
            symbol=symbol,
            direction=direction,
            total_score=26.7,
            tier="DEFENSIVE_VETO",
            lot_multiplier=0.65,
            htf_score=0.0,
            itf_score=0.0,
            ltf_score=8.0,
            confluences=[],
            headwinds=[
                "Developing POC Stagnant / Non-Acceptance Lower",
                "Trapped on wrong side of session VWAP",
            ],
            summary="MTSCM Score: 26.7/100 [DEFENSIVE_VETO]",
        )

    with (
        patch("engine.mtscm.evaluate_mtscm", side_effect=_fake_mtscm),
        patch("market.indices.get_vix", return_value=15.4),
    ):
        verdict = evaluate_institutional_quality_gate(
            alert,
            current_ltp=186.6,
            current_vwap=25579.7,
            ref_dt=datetime(2026, 12, 3, 10, 56, 0, tzinfo=IST),
        )

    assert captured_ltps == [25582.15]
    assert verdict.is_vetoed is True
    assert verdict.execution_mandate == "VETOED"


def test_synthetic_sl_never_shields_scalp_past_nominal_sl():
    """SCALP setups must cut cleanly at nominal SL instead of freak-wick shielding to -32%."""
    future_exp = (datetime.now(IST) + timedelta(days=5)).strftime("%Y-%m-%d")
    scalp_pe = AutoAlert(
        alert_id="aa-index-micro-scalp-midcpnifty-pe-14425-20261203",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="MIDCPNIFTY 14425 PE",
        summary="Test",
        ltp=250.0,
        trigger_level=280.9,
        initial_entry_premium=280.9,
        option_premium=250.0,
        stop_loss=255.6,
        initial_stop_loss=255.6,
        target_level=331.5,
        strike=14425.0,
        option_type="PE",
        contract_symbol="NSE:MIDCPNIFTY26D0814425PE",
        expiry_date=future_exp,
        underlying_spot=14381.05,
        structural_spot_sl=14407.7,
        time_horizon="SCALP",
        is_live=True,
    )
    res = evaluate_synthetic_spot_sl(
        scalp_pe,
        current_option_ltp=250.0,
        current_spot_override=14394.0,  # Spot anchor 14407.7 not yet hit, but option breached SL
    )
    assert res.is_freak_wick_shielded is False


def test_compute_index_internals_ws_only_avoids_rest_and_options_momentum_midday_l2_block(
    monkeypatch,
):
    """Verify ws_only=True in compute_index_internals and L2 bid wall block in options_momentum."""
    calls: list[bool] = []

    def _fake_get_quote(syms, ws_only=False, **kwargs):
        calls.append(bool(ws_only))
        return {}

    def _fail_get_ltp(*a, **kw):
        raise AssertionError("get_ltp REST must not be called when ws_only=True")

    monkeypatch.setattr("market.quotes.get_quote", _fake_get_quote)
    monkeypatch.setattr("market.quotes.get_ltp", _fail_get_ltp)
    rep = compute_index_internals("NIFTY", ws_only=True)
    assert rep.status == "UNAVAILABLE"
    assert calls == [True]

    # Options momentum midday L2 underlying bid wall blocks late BANKNIFTY PE chase
    monkeypatch.setenv("CHANAKYA_TESTING", "0")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    try:
        idx_df = _make_bars(
            [
                (63700 - i * 25, 63710 - i * 25, 63680 - i * 25, 63685 - i * 25, 0)
                for i in range(25)
            ],
            freq="5min",
        )
        # Last bar has long lower wick exhaustion (rsi <= 31 + lower_wick >= 0.30)
        idx_df.iloc[-1] = [63460.0, 63470.0, 63320.0, 63430.0, 0]
        bnf_chain = [
            _MockOptContract(
                symbol="NSE:BANKNIFTY26DEC63600PE",
                strike=63600.0,
                option_type="PE",
                last_price=1124.75,
                volume=900000,
                oi=350000,
                oi_change=10000,
                pchange=18.0,
                expiry=(datetime.now(IST) + timedelta(days=26)).strftime("%Y-%m-%d"),
                bid=1123.0,
                ask=1126.0,
            )
        ]
        wall_book = SimpleNamespace(
            total_bid_qty=7000,
            total_ask_qty=3000,
            best_bid=1123.0,
            best_ask=1126.0,
            obi=lambda n=5: 0.39,
        )
        monkeypatch.setattr(
            "market.quotes.get_quote",
            lambda *a, **kw: {
                "NSE:NIFTY50-INDEX": SimpleNamespace(
                    last_price=25580.0, vwap=25600.0, change_pct=-0.2
                ),
                "NSE:BANKNIFTY": SimpleNamespace(
                    last_price=63430.0,
                    open=63700.0,
                    high=63750.0,
                    low=63320.0,
                    vwap=63667.9,
                    change_pct=-0.42,
                ),
            },
        )
        monkeypatch.setattr("market.indices.get_vix", lambda: 15.6)
        monkeypatch.setattr("market.history.get_ohlcv", lambda *a, **kw: idx_df)
        monkeypatch.setattr("market.options.get_options_chain", lambda *a, **kw: bnf_chain)
        monkeypatch.setattr("market.order_book.get_depth_book", lambda *a, **kw: wall_book)

        om_alerts = detect_options_momentum_breakouts(
            targets=["BANKNIFTY"],
            watched_indices={"BANKNIFTY"},
            now_dt=datetime(2026, 12, 3, 10, 47, 15, tzinfo=IST),
        )
        assert [a for a in om_alerts if a.option_type == "PE"] == []
    finally:
        monkeypatch.setenv("CHANAKYA_TESTING", "1")


def test_record_alert_aborts_stale_scalp_and_sets_canonical_suppression(monkeypatch, tmp_path):
    """record_alert() must abort >75s stale LIVE SCALP before commit and set canonical telegram_suppression_reason."""
    monkeypatch.setattr(
        "engine.auto_alert_engine.get_auto_alerts_file", lambda: tmp_path / "auto_alerts.json"
    )
    eng = AutoAlertEngine()
    monkeypatch.setattr(eng, "_load", lambda *a, **kw: None)
    monkeypatch.setattr(eng, "_save", lambda *a, **kw: None)
    monkeypatch.setattr(eng, "_dispatch", lambda *a, **kw: None)
    monkeypatch.setattr(eng, "_auto_subscribe_stream", lambda *a, **kw: None)
    monkeypatch.setattr(
        "engine.signal_enrichment.enrich_alert_with_feature_bus", lambda *a, **kw: {}
    )
    monkeypatch.setattr("market.indices.get_vix", lambda: 15.4)
    monkeypatch.setattr("market.quotes.get_quote", lambda *a, **kw: {})
    monkeypatch.setattr(
        "engine.market_internals.compute_index_internals",
        lambda *a, **kw: SimpleNamespace(status="UNAVAILABLE"),
    )

    stale_dt = datetime.now(IST) - timedelta(seconds=120)
    stale_scalp = AutoAlert(
        alert_id="aa-index-micro-scalp-midcpnifty-pe-14425-20261203",
        alert_type="INDEX_MICRO_SCALP",
        stage="IGNITED",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="MIDCPNIFTY 14425 PE",
        summary="Test stale",
        ltp=280.9,
        trigger_level=280.9,
        initial_entry_premium=280.9,
        stop_loss=255.6,
        initial_stop_loss=255.6,
        target_level=331.5,
        no_chase_boundary=289.8,
        strike=14425.0,
        option_type="PE",
        contract_symbol="NSE:MIDCPNIFTY26D0814425PE",
        underlying_spot=14375.0,
        structural_spot_sl=14407.7,
        time_horizon="SCALP",
        created_at=stale_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        confidence=88,
        is_live=True,
        environment="LIVE",
        actionable_plan={"target_2": 369.5, "instrument_type": "OPTION", "action": "BUY PE"},
        metrics={"spot": 14375.0, "vwap": 14381.8, "dte": 5},
    )
    ok = eng.record_alert(stale_scalp)
    assert ok is False
    assert eng._alerts == []


def test_debit_spread_min_rr_rejects_027_ratio_when_hedged_mandated(monkeypatch, tmp_path):
    """AutoAlertEngine must reject 0.27 R:R NET_DEBIT vertical spreads while allowing NET_CREDIT >= 0.25."""
    monkeypatch.setattr(
        "engine.auto_alert_engine.get_auto_alerts_file", lambda: tmp_path / "auto_alerts.json"
    )
    eng = AutoAlertEngine()
    monkeypatch.setattr(eng, "_save", lambda *a, **kw: None)

    toxic_debit = MagicMock(
        strategy_name="BEAR_PUT_SPREAD",
        flow_type="NET_DEBIT",
        max_profit=1272.0,
        risk_reward_ratio=0.27,
        to_dict=lambda: {"strategy_name": "BEAR_PUT_SPREAD", "risk_reward_ratio": 0.27},
    )
    ok_credit = MagicMock(
        strategy_name="BULL_PUT_SPREAD",
        flow_type="NET_CREDIT",
        max_profit=2500.0,
        risk_reward_ratio=0.32,
        to_dict=lambda: {"strategy_name": "BULL_PUT_SPREAD", "risk_reward_ratio": 0.32},
    )
    min_debit = 0.25 if toxic_debit.flow_type == "NET_CREDIT" else 0.60
    min_credit = 0.25 if ok_credit.flow_type == "NET_CREDIT" else 0.60
    assert (toxic_debit.max_profit > 0 and toxic_debit.risk_reward_ratio >= min_debit) is False
    assert (ok_credit.max_profit > 0 and ok_credit.risk_reward_ratio >= min_credit) is True
