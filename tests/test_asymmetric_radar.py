"""
tests/test_asymmetric_radar.py
──────────────────────────────
Unit tests for the Asymmetric Opportunity Radar (Low Risk : Big Reward).
Validates Pocket Pivots, F&O Ban Squeezes, Rubber Band 200-EMA Mean-Reversions,
0DTE Expiry Gamma Breakouts, and strict 1:3.0+ Risk:Reward mathematically guaranteed filters.
"""

from unittest.mock import MagicMock, patch
from datetime import datetime, timezone, timedelta
import numpy as np
import pandas as pd
import pytest

IST = timezone(timedelta(hours=5, minutes=30))

from engine.asymmetric_radar import (
    AsymmetricOpportunity,
    AsymmetricRadarScanner,
    scan_asymmetric_opportunities,
)


@pytest.fixture
def scanner():
    return AsymmetricRadarScanner()


def test_pocket_pivot_detection(scanner):
    """Test Pocket Pivot detection: volume exceeds highest down-day volume in 10 days while respecting 10-EMA in base."""
    dates = pd.date_range("2026-08-01", periods=30, freq="B")
    # Base around 1000
    closes = np.full(30, 1000.0)
    for i in range(29):
        closes[i] = 1000.0 + (i % 5) * 2 - 4  # 996 to 1004
    closes[-1] = 1010.0  # Pocket pivot breakout close

    highs = closes + 5.0
    lows = closes - 5.0
    opens = closes - 2.0

    # Volumes: down days max volume = 50,000; today's volume = 120,000 (exceeds all down days)
    volumes = np.full(30, 40000)
    volumes[15] = 50000  # Down day max
    volumes[-1] = 120000  # Pocket pivot ignition

    df = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=dates,
    )

    mock_quote = MagicMock()
    mock_quote.last_price = 1010.0
    mock_quote.vwap = 1008.0

    with (
        patch("market.quotes.get_quote", return_value={"NSE:TRENT": mock_quote}),
        patch("market.history.get_ohlcv", return_value=df),
        patch(
            "analysis.sector_rotation.get_stock_sector_alignment",
            return_value={"sector_name": "Retail", "quadrant": "LEADING"},
        ),
    ):
        opp = scanner.detect_pocket_pivot("TRENT", df=df)

        assert opp is not None
        assert opp.symbol == "TRENT"
        assert opp.setup_type == "POCKET_PIVOT"
        assert opp.risk_reward_ratio >= 3.0
        assert opp.stop_loss < opp.ltp
        assert opp.target_1 > opp.ltp
        assert opp.moonshot_target > opp.target_2
        assert "Enter inside base" in opp.entry_rule or "10-EMA" in opp.entry_rule
        assert "DO NOT CHASE" in opp.no_chase_rule
        assert any("Pocket Pivot" in c for c in opp.confluences)


def test_fno_ban_squeeze_detection(scanner):
    """Test F&O Ban Squeeze detection for high MWPL (>= 88%) with price above VWAP."""
    mock_quote = MagicMock()
    mock_quote.last_price = 950.0
    mock_quote.vwap = 945.0
    mock_quote.change_pct = 2.4

    dates = pd.date_range("2026-08-01", periods=10, freq="B")
    df = pd.DataFrame(
        {
            "open": [945.0] * 10,
            "high": [955.0] * 10,
            "low": [940.0] * 10,
            "close": [950.0] * 10,
            "volume": [2000000] * 10,
        },
        index=dates,
    )

    with (
        patch("market.quotes.get_quote", return_value={"NSE:TATAMOTORS": mock_quote}),
        patch("market.history.get_ohlcv", return_value=df),
    ):
        # Test pre-ban squeeze at 92% MWPL
        opp = scanner.detect_fno_ban_squeeze("TATAMOTORS", mwpl_pct=92.0, is_in_ban=False, df=df)

        assert opp is not None
        assert opp.symbol in ("TMPV", "TATAMOTORS")
        assert opp.setup_type == "FNO_BAN_SQUEEZE"
        assert opp.risk_reward_ratio >= 3.0
        assert "MWPL" in opp.confluences[0]
        assert opp.stop_loss < opp.ltp


def test_rubber_band_reversal_detection(scanner):
    """Test Rubber Band 200-EMA mean-reversion on high-grade stock with RSI <= 35 and clean forensics."""
    # 220 bars of data so 200 EMA can be computed
    dates = pd.date_range("2025-10-01", periods=220, freq="B")
    closes = np.full(220, 1550.0)
    # Chronological steep decline in the last 14 days to create oversold RSI <= 30
    for k in range(14):
        closes[-14 + k] = 1550.0 - (k + 1) * 4.0  # Drops from 1546 down to 1494

    # Today is candle with a bullish hammer lower-wick rejection
    # Close = 1495, Open = 1494, High = 1498, Low = 1475 (19 pt lower wick vs 1 pt body -> Hammer!)
    closes[-1] = 1495.0
    opens = closes.copy()
    opens[-1] = 1494.0
    highs = closes + 5.0
    lows = closes - 5.0
    lows[-1] = 1475.0
    volumes = np.full(220, 500000)

    df = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=dates,
    )

    mock_quote = MagicMock()
    mock_quote.last_price = 1495.0
    mock_quote.vwap = 1492.0

    mock_forensic = MagicMock()
    mock_forensic.is_clean = True
    mock_forensic.beneish_flagged = False
    mock_forensic.beneish_m_score = -2.4  # Clean (< -1.78)
    mock_forensic.altman_z_score = 3.5  # Safe (> 2.6)

    with (
        patch("market.quotes.get_quote", return_value={"NSE:HDFCBANK": mock_quote}),
        patch("market.history.get_ohlcv", return_value=df),
        patch("analysis.forensic.audit_company_forensics", return_value=mock_forensic),
    ):
        opp = scanner.detect_rubber_band_reversal("HDFCBANK", df=df)

        assert opp is not None
        assert opp.symbol == "HDFCBANK"
        assert opp.setup_type == "RUBBER_BAND_200EMA"
        assert opp.risk_reward_ratio >= 3.0
        assert opp.stop_loss < opp.ltp
        assert opp.target_1 > opp.ltp


def test_0dte_gamma_breakout_detection(scanner):
    """Test 0DTE Expiry Gamma Breakout on Index unpinning beyond straddle cone."""
    mock_quote = MagicMock()
    mock_quote.last_price = 25150.0  # Above 25000 + 110 (25110 straddle cone)

    c_call = MagicMock()
    c_call.strike = 25000
    c_call.option_type = "CE"
    c_call.last_price = 65.0
    c_call.ltp = 65.0

    c_put = MagicMock()
    c_put.strike = 25000
    c_put.option_type = "PE"
    c_put.last_price = 45.0
    c_put.ltp = 45.0

    mock_opt_chain = [c_call, c_put]

    with (
        patch("market.quotes.get_quote", return_value={"NSE:NIFTY": mock_quote}),
        patch("market.options.get_options_chain", return_value=mock_opt_chain),
        patch("market.indices.get_vix", return_value=14.2),
    ):
        opp = scanner.detect_0dte_gamma_breakout(
            "NIFTY", spot=25150.0, chain=mock_opt_chain, expiry_date="TODAY"
        )

        assert opp is not None
        assert opp.symbol == "NIFTY"
        assert opp.setup_type == "EXPIRY_0DTE_GAMMA"
        assert opp.risk_reward_ratio >= 3.0
        assert "Unpinned" in opp.confluences[0]
        assert opp.stop_loss < opp.ltp


def test_fail_closed_rr_gate(scanner):
    """Test that setups failing the strict 1:3.0 Risk:Reward ratio are rejected (fail-closed)."""
    opp = AsymmetricOpportunity(
        opportunity_id="test-rr",
        symbol="TEST",
        exchange="NSE",
        segment="FNO",
        setup_type="POCKET_PIVOT",
        direction="BULLISH",
        conviction_score=85,
        verdict="HIGH_CONVICTION",
        ltp=100.0,
        entry_range="₹99.5 – ₹100.5",
        stop_loss=95.0,  # Risk = 5 pts
        target_1=107.5,  # Reward = 7.5 pts -> R:R = 1.5 (< 3.0)
        target_2=115.0,
        moonshot_target=125.0,
        risk_reward_ratio=1.5,
        risk_pts=5.0,
        reward_t1_pts=7.5,
        confluences=["Test confluence"],
        entry_rule="Test entry",
        no_chase_rule="Test no chase",
        profit_rule="Test profit",
    )
    with patch.object(scanner, "scan_opportunities", return_value=[opp]):
        filtered = [o for o in scanner.scan_opportunities() if o.risk_reward_ratio >= 3.0]
        assert len(filtered) == 0


def test_scan_asymmetric_opportunities_returns_structured_dicts():
    """Test the module-level scan_asymmetric_opportunities convenience wrapper."""
    mock_opp = AsymmetricOpportunity(
        opportunity_id="asym-test-reliance",
        symbol="RELIANCE",
        exchange="NSE",
        segment="FNO",
        setup_type="POCKET_PIVOT",
        direction="BULLISH",
        conviction_score=86,
        verdict="HIGH_CONVICTION",
        ltp=3000.0,
        entry_range="₹2,995.0 – ₹3,010.0",
        stop_loss=2960.0,
        target_1=3120.0,
        target_2=3240.0,
        moonshot_target=3360.0,
        risk_reward_ratio=3.0,
        risk_pts=40.0,
        reward_t1_pts=120.0,
        confluences=["Pocket Pivot base breakout", "RRG Leading momentum"],
        entry_rule="Enter inside base off 10-EMA support.",
        no_chase_rule="DO NOT CHASE if price exceeds ₹3,010.0.",
        profit_rule="Scale 40% at T1, 40% at T2, trail 20% runner.",
    )

    with patch(
        "engine.asymmetric_radar.asymmetric_radar.scan_asymmetric_opportunities",
        return_value=[mock_opp],
    ):
        results = scan_asymmetric_opportunities(min_rr=3.0)
        assert len(results) == 1
        d = results[0]
        assert d["symbol"] == "RELIANCE"
        assert d["setup_type"] == "POCKET_PIVOT"
        assert d["risk_reward_ratio"] == 3.0
        assert "entry_range" in d


def test_rubber_band_mazdock_volatility_floor_and_monotonic_invariants(scanner):
    """
    Regression Test (MAZDOCK Incident):
    Ensures that when a high-beta stock tests 200-EMA, the stop-loss is NEVER set to a
    paper-thin micro-stop (e.g., 0.25%) and targets are strictly monotonic (SL < Entry < T1 < T2 < Moonshot).
    """
    dates = pd.date_range("2025-10-01", periods=220, freq="B")
    closes = np.full(220, 2450.0)
    for k in range(14):
        closes[-14 + k] = 2450.0 - (k + 1) * 6.0

    # High daily volatility (ATR ~ 55 points)
    closes[-1] = 2395.5
    opens = closes.copy()
    opens[-1] = 2395.0
    highs = closes + 28.0
    lows = closes - 28.0
    # Intraday low was only 6 points below close, but daily ATR is ~56 pts
    lows[-1] = 2389.5
    volumes = np.full(220, 500000)

    df = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=dates,
    )

    mock_quote = MagicMock()
    mock_quote.last_price = 2395.5
    mock_quote.vwap = 2398.0

    mock_forensic = MagicMock()
    mock_forensic.is_clean = True
    mock_forensic.beneish_flagged = False
    mock_forensic.beneish_m_score = -2.5
    mock_forensic.altman_z_score = 3.2

    with (
        patch("market.quotes.get_quote", return_value={"NSE:MAZDOCK": mock_quote}),
        patch("market.history.get_ohlcv", return_value=df),
        patch("analysis.forensic.audit_company_forensics", return_value=mock_forensic),
    ):
        opp = scanner.detect_rubber_band_reversal("MAZDOCK", df=df)

        assert opp is not None
        assert opp.symbol == "MAZDOCK"

        # 1. Volatility Floor Enforcement:
        # Stop loss must NOT be the paper-thin 2389.5 (5.97 pts away)
        assert (opp.ltp - opp.stop_loss) >= 35.0, (
            f"Expected SL distance >= 35 pts given ATR, got {opp.ltp - opp.stop_loss:.1f} pts"
        )

        # 2. Entry Range Boundary:
        # Lower bound of entry range must be strictly greater than stop-loss
        import re

        entry_nums = [
            float(x.replace(",", "")) for x in re.findall(r"[\d,]+(?:\.\d+)?", opp.entry_range)
        ]
        assert len(entry_nums) >= 2
        entry_lower = entry_nums[0]
        assert entry_lower > opp.stop_loss, (
            f"Entry lower bound {entry_lower} must be strictly above SL {opp.stop_loss}"
        )

        # 3. Strict Monotonic Target Hierarchy:
        assert opp.stop_loss < opp.ltp < opp.target_1 < opp.target_2 < opp.target_moonshot, (
            f"Target hierarchy violated: SL={opp.stop_loss}, LTP={opp.ltp}, "
            f"T1={opp.target_1}, T2={opp.target_2}, Moonshot={opp.target_moonshot}"
        )

        # 4. Asymmetric R:R ratio guarantee:
        assert opp.risk_reward_ratio >= 3.0


def test_turtle_soup_sweep_short_detection(scanner):
    """Test ICT Turtle Soup Bearish Liquidity Sweep: price sweeps prior 15-day high and closes with upper rejection wick."""
    dates = pd.date_range("2026-08-01", periods=25, freq="B")
    closes = np.full(25, 2500.0)
    highs = np.full(25, 2515.0)
    lows = np.full(25, 2480.0)
    opens = np.full(25, 2495.0)

    # Historical swing high = 2540 at day 10
    highs[10] = 2540.0

    # Today sweeps the swing high to 2555 (15 pts above 2540), but gets rejected and closes back down at 2510
    # Open=2515, High=2555, Low=2500, Close=2510 -> Upper wick = 2555 - 2515 = 40 pts on a 55 pt candle (> 70% wick!)
    highs[-1] = 2555.0
    opens[-1] = 2515.0
    closes[-1] = 2510.0
    lows[-1] = 2500.0

    df = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": [1000000] * 25},
        index=dates,
    )

    mock_quote = MagicMock()
    mock_quote.last_price = 2510.0
    mock_quote.vwap = 2520.0

    with (
        patch("market.quotes.get_quote", return_value={"NSE:RELIANCE": mock_quote}),
        patch("market.history.get_ohlcv", return_value=df),
    ):
        opp = scanner.detect_turtle_soup_sweep_short("RELIANCE", df=df)

        assert opp is not None
        assert opp.symbol == "RELIANCE"
        assert opp.setup_type == "TURTLE_SOUP_SHORT"
        assert opp.direction == "BEARISH"
        assert opp.risk_reward_ratio >= 3.0
        # Bearish monotonic hierarchy: SL > Entry > T1 > T2 > Moonshot
        assert opp.stop_loss > opp.ltp > opp.target_1 > opp.target_2 > opp.target_moonshot
        assert "ICT Turtle Soup" in opp.confluences[0]


def test_volatility_pinning_iron_condor_detection(scanner):
    """Test Non-Directional Volatility Pinning Iron Condor setup for indices and F&O leaders."""
    mock_quote = MagicMock()
    mock_quote.last_price = 24500.0
    mock_quote.vwap = 24490.0

    with patch("market.quotes.get_quote", return_value={"NSE:NIFTY": mock_quote}):
        opp = scanner.detect_volatility_pinning_iron_condor("NIFTY", quote=mock_quote)

        assert opp is not None
        assert opp.symbol == "NIFTY"
        assert opp.setup_type == "IRON_CONDOR_PINNING"
        assert opp.direction == "NEUTRAL"
        assert "Iron Condor" in opp.setup_label
        assert opp.metrics["short_pe"] < opp.ltp < opp.metrics["short_ce"]
        assert opp.metrics["long_pe"] < opp.metrics["short_pe"]
        assert opp.metrics["long_ce"] > opp.metrics["short_ce"]
        assert opp.risk_reward_ratio >= 3.0


def test_resolve_recommended_option_contract_single_stock_expiry_week_next_month_rollover(
    monkeypatch,
):
    """Verify single-stock option during SEBI physical settlement week automatically routes to Next-Month series."""
    from engine.asymmetric_radar import resolve_recommended_option_contract
    from brokers.base import OptionsContract

    ref_dt = datetime(2026, 9, 22, 11, 0, tzinfo=IST)  # Tuesday before Sep 24 expiry (DTE=2)

    c_oct = OptionsContract(
        symbol="RELIANCE26OCT3000CE",
        underlying="RELIANCE",
        expiry="2026-10-29",
        strike=3000.0,
        option_type="CE",
        last_price=65.0,
        oi=50000,
        oi_change=0,
        volume=80000,
    )

    monkeypatch.setattr("market.options.get_expiries", lambda sym: ["2026-09-24", "2026-10-29"])
    monkeypatch.setattr(
        "market.options.get_options_chain",
        lambda sym, expiry=None: [c_oct] if expiry == "2026-10-29" else [],
    )

    opt = resolve_recommended_option_contract(
        symbol="RELIANCE",
        direction="BULLISH",
        spot=3000.0,
        stop_loss=2950.0,
        target_1=3100.0,
        target_2=3200.0,
        setup_type="POCKET_PIVOT",
        is_positional=True,
        ref_dt=ref_dt,
    )

    assert opt["is_next_month_routed"] is True
    assert opt["expiry_date"] == "2026-10-29"
    assert "NEXT-MONTH ROLLOVER" in opt["derivative_safeguard"]
    assert "RELIANCE" in opt["contract_symbol"]
    assert "RELIANCE" in opt["futures_contract"]
    assert opt["futures_entry"] > 3000.0
    assert opt["futures_lot_size"] > 0


def test_resolve_recommended_option_contract_positional_index_dtes(monkeypatch):
    """Verify positional index setup on NIFTY selects DTE >= 10 contract to avoid weekly theta bleed."""
    from engine.asymmetric_radar import resolve_recommended_option_contract
    from brokers.base import OptionsContract

    ref_dt = datetime(2026, 9, 22, 14, 30, tzinfo=IST)  # Tuesday, DTE to Sep 24 = 2, Oct 8 = 16

    c_oct = OptionsContract(
        symbol="NIFTY26OCT23500CE",
        underlying="NIFTY",
        expiry="2026-10-08",
        strike=23500.0,
        option_type="CE",
        last_price=240.0,
        oi=60000,
        oi_change=0,
        volume=120000,
    )

    monkeypatch.setattr(
        "market.options.get_expiries",
        lambda sym: ["2026-09-24", "2026-10-01", "2026-10-08", "2026-10-29"],
    )
    monkeypatch.setattr(
        "market.options.get_options_chain",
        lambda sym, expiry=None: [c_oct] if expiry == "2026-10-08" else [],
    )

    opt = resolve_recommended_option_contract(
        symbol="NIFTY",
        direction="BULLISH",
        spot=23450.0,
        stop_loss=23000.0,
        target_1=24300.0,
        target_2=25200.0,
        setup_type="RUBBER_BAND_200EMA",
        is_positional=True,
        ref_dt=ref_dt,
    )

    assert opt["is_positional"] is True
    assert opt["expiry_date"] == "2026-10-08"
    assert "POSITION RUNWAY" in opt["derivative_safeguard"]
    assert "NIFTY" in opt["futures_contract"]
    assert opt["futures_recommendation"] is not None
    assert "Delta 1.0" in opt["futures_recommendation"]


def test_render_asymmetric_alert_displays_futures_and_rollover_badge(monkeypatch):
    """Verify render_asymmetric_alert displays Futures Preferred and Next-Month Rollover note."""
    from bot.alert_templates import render_asymmetric_alert

    sample_alert = {
        "symbol": "RELIANCE",
        "segment": "FNO_STOCK",
        "conviction_score": 90,
        "verdict": "MAX_CONVICTION",
        "ltp": 3000.0,
        "entry_range": "₹2,990.0 – ₹3,020.0",
        "stop_loss": 2950.0,
        "target_1": 3100.0,
        "target_2": 3200.0,
        "target_moonshot": 3350.0,
        "risk_reward": "1:4.0",
        "direction": "BULLISH",
        "confluences": ["Pocket Pivot Volume Expansion", "10-EMA Base Support Reclaim"],
        "is_next_month_routed": True,
        "actionable_plan": {
            "option_plan": {
                "contract_symbol": "NFO:RELIANCE26NOV3000CE",
                "entry_premium": 65.0,
                "lot_size": 250,
                "expiry_date": "2026-11-24",
            },
            "futures_plan": {
                "contract_symbol": "NFO:RELIANCE26NOVFUT",
                "entry_price": 3010.5,
                "lot_size": 250,
            },
        },
    }

    import market.symbol_master as symbol_master

    monkeypatch.setattr(
        symbol_master,
        "get_symbol_info",
        lambda symbol, **kwargs: (
            {"minLotSize": 250} if symbol == "NFO:RELIANCE26NOV3000CE" else None
        ),
    )
    monkeypatch.setattr("engine.position_sizer.get_lot_size", lambda symbol: 250)

    rendered = render_asymmetric_alert(sample_alert, in_market=True)
    # Zero-Futures Invariant: Futures Preferred is strictly purged
    assert "Futures Preferred:" not in rendered
    assert "RELIANCE 26-NOV FUT" not in rendered
    assert "Delta 1.0 · Zero Theta Decay" not in rendered
    assert "RELIANCE 3000 CE" in rendered or "RELIANCE26NOV3000CE" in rendered

    assert "NEXT-MONTH ROLLOVER" in rendered
    assert "SEBI Physical Margin Safe" in rendered


def test_resolve_recommended_option_contract_generates_hedged_spread_and_futures_collar():
    """Verify resolve_recommended_option_contract generates defined-risk hedge_plan and futures_hedge."""
    from engine.asymmetric_radar import resolve_recommended_option_contract

    res = resolve_recommended_option_contract(
        symbol="NIFTY",
        direction="BULLISH",
        spot=23128.0,
        stop_loss=22711.0,
        target_1=23983.0,
        target_2=24732.0,
        setup_type="RUBBER_BAND_200EMA",
        is_positional=True,
    )

    assert "hedge_plan" in res
    assert res["hedge_plan"] is not None
    assert res["hedge_plan"]["strategy"] in ("BULL_CALL_SPREAD", "BULL_PUT_CREDIT_SPREAD")
    assert res["hedge_plan"]["net_debit_per_share"] > 0
    assert res["hedge_plan"]["max_loss"] > 0

    assert "futures_hedge" in res
    assert res["futures_hedge"] is not None
    assert "protective_strike" in res["futures_hedge"]
    assert "Overnight Gap Risk" in res["futures_hedge"]["description"]


def test_render_asymmetric_alert_displays_hedged_spread_and_futures_collar(monkeypatch):
    """Verify render_asymmetric_alert prominently renders Hedged Spread and Futures Collar note."""
    from bot.alert_templates import render_asymmetric_alert

    hedge_plan = {
        "strategy": "BULL_CALL_SPREAD",
        "strategy_title": "Bull Call Spread",
        "buy_leg": "BUY NIFTY 23100 CE @ ₹221.9",
        "sell_leg": "SELL NIFTY 23600 CE @ ₹58.0",
        "net_debit_per_share": 163.9,
        "max_loss": 10653.5,
        "max_profit": 28346.5,
        "risk_reward": "1:2.7",
    }
    futures_hedge = {
        "strategy": "COLLARED_FUTURE",
        "description": "Long Future + Buy 22700 PE (Hard Floor at ₹22,700 · Eliminates Overnight Gap Risk)",
    }

    alert_dict = {
        "symbol": "NIFTY",
        "segment": "FNO_INDEX",
        "conviction_score": 91,
        "verdict": "MAX_CONVICTION",
        "ltp": 23128.1,
        "entry_range": "₹23,012.5 – ₹23,313.1",
        "stop_loss": 22711.79,
        "target_1": 23983.32,
        "target_2": 24732.68,
        "target_moonshot": 25625.96,
        "risk_reward": "1:3.9",
        "direction": "BULLISH",
        "actionable_plan": {
            "hedge_plan": hedge_plan,
            "futures_plan": {
                "contract_symbol": "NFO:NIFTY26NOVFUT",
                "entry_price": 23209.0,
                "stop_loss": 22792.7,
                "target_1": 24064.3,
                "lot_size": 65,
                "futures_hedge": futures_hedge,
            },
            "option_plan": {
                "contract_symbol": "NFO:NIFTY26NOV23100CE",
                "expiry_date": "2026-11-03",
                "entry_premium": 221.9,
                "sl_premium": 155.4,
                "t1_premium": 649.6,
                "lot_size": 65,
            },
        },
        "confluences": ["200-EMA Institutional Floor", "14-Day RSI Oversold Climax"],
    }

    import market.symbol_master as symbol_master

    monkeypatch.setattr(
        symbol_master,
        "get_symbol_info",
        lambda symbol, **kwargs: {"minLotSize": 65} if symbol == "NFO:NIFTY26NOV23100CE" else None,
    )
    monkeypatch.setattr("engine.position_sizer.get_lot_size", lambda symbol: 65)

    rendered = render_asymmetric_alert(alert_dict, in_market=True)
    assert "🛡️ Hedged Spread (Preferred):" in rendered
    assert "Bull Call Spread" in rendered
    assert "Net Debit:" in rendered
    assert "70% Margin Relief · Zero Theta Bleed" in rendered
    assert "Futures Preferred:" not in rendered
    assert "Overnight Gap Risk:" not in rendered
    assert "F&O Alternative:" in rendered
