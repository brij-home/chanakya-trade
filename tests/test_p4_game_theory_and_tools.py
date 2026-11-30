"""
tests/test_p4_game_theory_and_tools.py — Phase P4 Regression & Tooling Tests
============================================================================
Validates:
  1. Game-Theory Trapped Cohort detection (bull trap / bear trap, effort-vs-result,
     divergent delta, L2 fleeing walls, participant crowding, VPIN, GEX assumption tag).
  2. Honest UNAVAILABLE / zero-volume safety on spot index bars & missing feeds.
  3. Integration into engine/trap_invalidator.py.
  4. Registration & read-only/concurrency safety of the 6 new deterministic agent tools.
"""

from __future__ import annotations

import pandas as pd

from agent.tools import build_registry
from engine.game_theory_trap import analyze_game_theory_traps
from engine.trap_invalidator import audit_trade_for_traps
from market.participant_oi import ParticipantOISummary, unavailable_participant_oi_summary


def _make_df(rows: list[tuple[float, float, float, float, float]]) -> pd.DataFrame:
    idx = pd.date_range("2026-11-15 09:15", periods=len(rows), freq="15min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"], index=idx)


def test_p4_game_theory_bull_trap_bear_trap_crowding_and_gex():
    rows = [
        (100.0, 102.0, 99.0, 101.0, 10_000),
        (101.0, 103.0, 100.0, 102.0, 10_500),
        (102.0, 104.0, 101.0, 103.0, 11_000),
        (103.0, 104.5, 102.0, 103.5, 11_000),
        (103.5, 105.0, 102.5, 104.0, 11_500),
        (104.0, 105.2, 103.0, 104.5, 12_000),
        (104.5, 105.5, 103.5, 104.8, 12_000),
        (104.8, 105.6, 104.0, 105.0, 12_500),
        (105.0, 105.8, 104.2, 105.2, 12_000),
        (105.2, 105.9, 104.5, 105.4, 12_500),
        (105.4, 106.0, 104.6, 105.6, 13_000),
        # Bull trap bar: sweeps above prior high 105.9 to 108.5, heavy vol, closes back at 105.1 with 75%+ upper wick
        (105.5, 108.5, 104.8, 105.1, 32_000),
    ]
    df_trap = _make_df(rows)
    df_trap["delta"] = [100] * 9 + [-300, -400, -1200]

    crowded_poi = ParticipantOISummary(
        as_of_date="2026-11-28",
        fii_index_long_ratio=0.84,
        fii_net_index_futures=90000,
        fii_net_stock_futures=40000,
        pro_net_index_futures=-30000,
        client_net_index_futures=60000,
        dii_net_index_futures=-10000,
        fii_index_pcr=1.10,
        pro_index_pcr=1.25,
        client_index_pcr=0.65,
        market_bias="BULLISH",
        status="AVAILABLE",
    )

    rep_long = analyze_game_theory_traps(
        "NIFTY",
        direction="BULLISH",
        df_bars=df_trap,
        participant_oi=crowded_poi,
        gex_data={"gamma_regime": "POSITIVE", "call_wall": 105.3},
        orderbook_snapshot={"fleeing_bid_wall": True},
        vpin_score=0.81,
        spot=105.1,
    )
    assert rep_long.trap_detected is True
    assert rep_long.recommended_action == "HARD_VETO_TRAP"
    assert rep_long.trapped_cohort == "TRAPPED_BREAKOUT_LONGS"
    assert rep_long.fade_direction == "BEARISH"
    assert any("dealer_inventory_assumption" in tag for tag in rep_long.assumption_tags)
    assert "HIGH_VPIN_ADVERSE_SELECTION" in rep_long.flags
    assert "L2_FLEEING_BID_MIRAGE" in rep_long.flags

    # Bearish perspective sees the SAME bull trap as forced liquidation fuel!
    rep_short = analyze_game_theory_traps(
        "NIFTY",
        direction="BEARISH",
        df_bars=df_trap,
        spot=105.1,
    )
    assert rep_short.trap_detected is False
    assert "TRAPPED_LONGS_SHORT_FUEL" in rep_short.flags
    assert rep_short.recommended_action == "FADE_OPPORTUNITY"

    # Trap Invalidator picks up Game-Theory bull trap cleanly
    audit = audit_trade_for_traps("NIFTY", "LONG", 105.1, 103.5, 109.0, df_bars=df_trap)
    assert audit.is_trap is True
    assert any("BULL_TRAP" in f for f in audit.flags)


def test_p4_unavailable_spot_zero_volume_honesty():
    rows = [
        (100.0 + i * 0.2, 101.0 + i * 0.2, 99.5 + i * 0.2, 100.5 + i * 0.2, 0.0) for i in range(20)
    ]
    df_zero = _make_df(rows)
    poi_unavail = unavailable_participant_oi_summary()
    rep = analyze_game_theory_traps(
        "NIFTY", direction="BULLISH", df_bars=df_zero, participant_oi=poi_unavail
    )
    assert rep.crowding_status == "UNAVAILABLE"
    assert rep.trap_detected is False

    # Zero-volume bars do NOT trigger bogus DRY_VOLUME_BREAKOUT in trap_invalidator
    audit = audit_trade_for_traps("NIFTY", "LONG", 104.3, 102.0, 110.0, df_bars=df_zero)
    assert "DRY_VOLUME_BREAKOUT" not in audit.flags


def test_p4_agent_tools_registered_readonly_and_safe():
    reg = build_registry()
    expected = (
        "analyze_auction_profile",
        "analyze_darvas_box",
        "analyze_multi_bar_cvd",
        "analyze_mtf_three_candle",
        "analyze_participant_positioning",
        "analyze_game_theory_traps",
    )
    for name in expected:
        assert name in reg._tools, f"Missing P4 tool {name}"
        assert reg.is_read_only(name) is True
        assert reg.is_destructive(name) is False
        assert reg._tools[name]["is_concurrency_safe"] is True
        assert reg._tools[name]["permission"] == "auto"
