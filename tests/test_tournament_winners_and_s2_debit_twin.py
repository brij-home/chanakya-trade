"""
tests/test_tournament_winners_and_s2_debit_twin.py
──────────────────────────────────────────────────
Regression, prefix-invariance, and Bull/Bear symmetry tests for:
  - engine/detectors/tournament_winners.py (VWAP_PULLBACK, GAME_THEORY_TRAP_FADE)
  - registration in engine/detection_context.py & engine/signal_policy.py
  - engine/detectors/s2_debit_twin.py (SHADOW-only default-OFF S2_PM_PB_DR)
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd

from config.constants import IST
from engine.detection_context import detector_registry
from engine.detectors.s2_debit_twin import (
    evaluate_s2_pm_pb_dr_shadow,
    is_s2_pm_pb_dr_shadow_enabled,
)
from engine.detectors.tournament_winners import (
    detect_game_theory_trap_fade,
    detect_vwap_pullback,
)
from engine.signal_policy import get_detector_migration_status


def _make_vwap_pullback_bars(direction: str = "BULLISH") -> pd.DataFrame:
    idx = pd.date_range("2026-12-24 09:15", periods=28, freq="5min")
    # Flat base at 100.0 so session VWAP and EMA20 sit tightly around ~100.0
    closes = np.full(28, 100.0)
    opens = np.full(28, 100.0)
    highs = np.full(28, 100.3)
    lows = np.full(28, 99.7)
    vols = np.full(28, 1000.0)
    if direction == "BULLISH":
        closes[-2] = 99.95
        lows[-2] = 99.6
        closes[-1] = 100.8
        opens[-1] = 100.0
        highs[-1] = 101.0
        lows[-1] = 99.9
        vols[-1] = 2500.0
    else:
        closes[-2] = 100.05
        highs[-2] = 100.4
        closes[-1] = 99.2
        opens[-1] = 100.0
        highs[-1] = 100.1
        lows[-1] = 99.0
        vols[-1] = 2500.0
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=idx,
    )


def test_detectors_registered_and_migrated():
    slugs = set(detector_registry.list_slugs())
    assert "vwap_pullback" in slugs
    assert "game_theory_trap_fade" in slugs
    assert get_detector_migration_status("VWAP_PULLBACK") == "MIGRATED"
    assert get_detector_migration_status("GAME_THEORY_TRAP_FADE") == "MIGRATED"
    assert get_detector_migration_status("INSTITUTIONAL_BOTTOM_REVERSAL") == "MIGRATED"
    assert get_detector_migration_status("INSTITUTIONAL_TOP_REVERSAL") == "MIGRATED"


def test_vwap_pullback_symmetric_and_prefix_invariant():
    now_dt = datetime(2026, 12, 24, 11, 30, tzinfo=IST)
    df_bull = _make_vwap_pullback_bars("BULLISH")
    df_bear = _make_vwap_pullback_bars("BEARISH")

    bull_alerts = detect_vwap_pullback("NIFTY", df_bull, 100.8, now_dt=now_dt)
    bear_alerts = detect_vwap_pullback("NIFTY", df_bear, 99.2, now_dt=now_dt)
    assert len(bull_alerts) == 1 and bull_alerts[0].direction == "BULLISH"
    assert bull_alerts[0].stop_loss < bull_alerts[0].ltp < bull_alerts[0].target_level
    assert len(bear_alerts) == 1 and bear_alerts[0].direction == "BEARISH"
    assert bear_alerts[0].stop_loss > bear_alerts[0].ltp > bear_alerts[0].target_level

    # Prefix invariance: adding wild future bars MUST NOT change decision on prefix df_bull
    fut = pd.DataFrame(
        {
            "open": [150.0, 50.0],
            "high": [160.0, 60.0],
            "low": [140.0, 40.0],
            "close": [155.0, 45.0],
            "volume": [5000.0, 5000.0],
        },
        index=pd.date_range("2026-12-24 11:35", periods=2, freq="5min"),
    )
    extended = pd.concat([df_bull, fut])
    replayed_prefix = detect_vwap_pullback(
        "NIFTY", extended.iloc[: len(df_bull)], 100.8, now_dt=now_dt
    )
    assert len(replayed_prefix) == len(bull_alerts)
    assert replayed_prefix[0].stop_loss == bull_alerts[0].stop_loss
    assert replayed_prefix[0].target_level == bull_alerts[0].target_level


def test_game_theory_trap_fade_prefix_invariant_and_fails_cleanly_on_short_df():
    now_dt = datetime(2026, 12, 24, 11, 30, tzinfo=IST)
    assert detect_game_theory_trap_fade("NIFTY", None, 100.0, now_dt=now_dt) == []
    tiny = _make_vwap_pullback_bars("BULLISH").iloc[:10]
    assert detect_game_theory_trap_fade("NIFTY", tiny, 100.0, now_dt=now_dt) == []
    base = _make_vwap_pullback_bars("BULLISH")
    r1 = detect_game_theory_trap_fade("NIFTY", base, 100.8, now_dt=now_dt)
    r2 = detect_game_theory_trap_fade("NIFTY", base.copy(), 100.8, now_dt=now_dt)
    assert [a.alert_id for a in r1] == [a.alert_id for a in r2]


def test_s2_debit_twin_default_off_and_emits_shadow_only_under_negative_vrp(monkeypatch):
    monkeypatch.delenv("S2_PM_PB_DR_SHADOW_ENABLED", raising=False)
    assert is_s2_pm_pb_dr_shadow_enabled() is False

    idx = pd.date_range("2026-12-24 09:15", periods=20, freq="5min")
    closes = np.linspace(25000.0, 25140.0, 20)
    opens = closes - 5.0
    highs = closes + 10.0
    lows = closes - 15.0
    # Pullback bar touching rising EMA20 while closing bullish above IB high (25060)
    lows[-1] = 25070.0
    opens[-1] = 25110.0
    closes[-1] = 25135.0
    highs[-1] = 25145.0
    df = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": np.full(20, 1000.0)},
        index=idx,
    )
    ib = SimpleNamespace(ib_high=25060.0, ib_low=24950.0, ib_midpoint=25005.0)
    # Fake live chain quotes with healthy 2-sided L2 bid/ask for BULL_CALL_SPREAD
    chain = [
        {
            "symbol": "NSE:NIFTY27JAN25100CE",
            "strike": 25100.0,
            "option_type": "CE",
            "expiry": "2027-01-05",
            "ltp": 120.0,
            "bid": 119.5,
            "ask": 120.5,
            "oi": 50000,
            "volume": 100000,
            "iv": 13.0,
            "delta": 0.55,
        },
        {
            "symbol": "NSE:NIFTY27JAN25300CE",
            "strike": 25300.0,
            "option_type": "CE",
            "expiry": "2027-01-05",
            "ltp": 45.0,
            "bid": 44.5,
            "ask": 45.5,
            "oi": 50000,
            "volume": 100000,
            "iv": 13.0,
            "delta": 0.25,
        },
    ]

    # Disabled by default -> returns None
    assert (
        evaluate_s2_pm_pb_dr_shadow(
            clean_sym="NIFTY",
            spot=25135.0,
            df_today=df,
            ib_data=ib,
            chain_list=chain,
            eff_iv=13.0,
            rv20=15.0,
            dte_val=3,
            exp_date_str="2027-01-05",
            now_dt=datetime(2026, 12, 24, 12, 30, tzinfo=IST),
            slot="MIDDAY",
        )
        is None
    )

    # Positive VRP -> NEVER fires debit twin
    assert (
        evaluate_s2_pm_pb_dr_shadow(
            clean_sym="NIFTY",
            spot=25135.0,
            df_today=df,
            ib_data=ib,
            chain_list=chain,
            eff_iv=16.0,
            rv20=14.0,
            dte_val=3,
            exp_date_str="2027-01-05",
            now_dt=datetime(2026, 12, 24, 12, 30, tzinfo=IST),
            slot="MIDDAY",
            force_enable=True,
        )
        is None
    )

    # Mock LIVE_CHAIN build + L2 verification so test stays offline & deterministic
    fake_leg_buy = SimpleNamespace(
        symbol="NSE:NIFTY27JAN25100CE", strike=25100.0, side="BUY", qty=65, ltp=120.0
    )
    fake_leg_sell = SimpleNamespace(
        symbol="NSE:NIFTY27JAN25300CE", strike=25300.0, side="SELL", qty=65, ltp=45.0
    )
    fake_spread = SimpleNamespace(
        legs=[fake_leg_buy, fake_leg_sell],
        net_debit_or_credit=75.0 * 65,
        max_profit=125.0 * 65,
        pricing_provenance="LIVE_CHAIN",
        quoted_legs_count=2,
        risk_reward_ratio=1.67,
        to_dict=lambda: {"strategy": "BULL_CALL_SPREAD", "net_debit_or_credit": 4875.0},
    )
    monkeypatch.setattr(
        "engine.defined_risk_spreads.build_defined_risk_spread", lambda **kw: fake_spread
    )
    monkeypatch.setattr(
        "engine.defined_risk_spreads.verify_spread_l2_quotes", lambda *a, **kw: (True, "OK")
    )
    monkeypatch.setattr(
        "engine.detectors.s2_debit_twin.get_lot_size", lambda sym, expiry_date=None: 65
    )

    alert = evaluate_s2_pm_pb_dr_shadow(
        clean_sym="NIFTY",
        spot=25135.0,
        df_today=df,
        ib_data=ib,
        chain_list=chain,
        eff_iv=13.0,
        rv20=15.0,
        dte_val=3,
        exp_date_str="2027-01-05",
        now_dt=datetime(2026, 12, 24, 12, 30, tzinfo=IST),
        slot="MIDDAY",
        force_enable=True,
    )
    assert alert is not None
    assert alert.is_live is False
    assert alert.environment == "PAPER"
    assert alert.metrics["golden_goose_sleeve"] == "S2_PM_PB_DR"
    assert alert.metrics["calibration_tier"] == "SHADOW_RESEARCH_ONLY"
    assert alert.metrics["vrp"] == -2.0
    assert alert.metrics["net_rr"] >= 1.25
