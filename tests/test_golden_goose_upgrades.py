"""Deterministic regression tests for Blind-OOS verified Golden Goose upgrades (`S1..S4`), multi-leg PaperShadowExecutor, and non-double-counted Meta-Model gating."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from config.constants import IST
import engine.order_lifecycle as ol
from engine.paper_shadow_executor import PaperShadowExecutor
from storage.state_db import summarize_execution_tco


def _make_daily_prior(end_date: str = "2026-12-07", close_px: float = 25000.0) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=30)
    rng = np.random.default_rng(42)
    rets = rng.normal(0.0, 0.004, len(dates))
    closes = close_px * np.cumprod(1.0 + rets)
    closes[-1] = close_px
    return pd.DataFrame(
        {
            "open": closes * 0.998,
            "high": closes * 1.005,
            "low": closes * 0.995,
            "close": closes,
            "volume": 100_000.0,
        },
        index=dates,
    )


def _make_option_chain(
    *,
    sym: str = "NIFTY",
    spot: float = 25000.0,
    expiry: str = "2026-12-08",
    iv: float = 20.0,
    pos_gex: bool = True,
) -> list[SimpleNamespace]:
    chain: list[SimpleNamespace] = []
    atm = round(spot / 50.0) * 50.0
    for offset in range(-8, 9):
        k = atm + offset * 50.0
        for ot in ("CE", "PE"):
            itm = max(0.0, (spot - k) if ot == "CE" else (k - spot))
            tv = max(5.0, 110.0 * np.exp(-abs(k - spot) / 220.0))
            px = round(itm + tv, 2)
            raw_d = (
                max(0.04, min(0.95, 0.50 + (spot - k) / 450.0))
                if ot == "CE"
                else -max(0.04, min(0.95, 0.50 + (k - spot) / 450.0))
            )
            oi_ce = 800_000 if pos_gex else 100_000
            oi_pe = 200_000 if pos_gex else 900_000
            chain.append(
                SimpleNamespace(
                    symbol=f"NSE:{sym}26DEC{int(k)}{ot}",
                    strike=float(k),
                    option_type=ot,
                    last_price=px,
                    best_bid=round(px - 0.5, 2),
                    best_ask=round(px + 0.5, 2),
                    expiry=expiry,
                    iv=float(iv),
                    gamma=0.0012,
                    delta=float(raw_d),
                    oi=oi_ce if ot == "CE" else oi_pe,
                    volume=50_000,
                )
            )
    return chain


def test_s1_0dte_afternoon_breakout_debit_spread_and_cutoff():
    from engine.detectors.afternoon_thrust import detect_afternoon_thrust

    # 2026-12-08 is a Tuesday -> NIFTY 0DTE weekly expiry
    ts = pd.date_range("2026-12-08 09:15", "2026-12-08 12:40", freq="5min", tz=IST)
    rows = []
    px = 25000.0
    for t in ts:
        if t.time() <= datetime.strptime("12:30", "%H:%M").time():
            px += 1.0  # gradual climb in 25000..25040
        else:
            px += 35.0  # explosive breakout above morning range + VWAP + rising EMA20
        rows.append(
            {
                "open": px - 3.0,
                "high": px + 5.0,
                "low": px - 6.0,
                "close": px,
                "volume": 25_000.0,
            }
        )
    df = pd.DataFrame(rows, index=ts)
    ltp = float(df["close"].iloc[-1])

    alert = detect_afternoon_thrust(
        symbol="NIFTY",
        df_5m=df,
        ltp=ltp,
        vwap=ltp - 45.0,
        rvol=1.6,
        ref_time=datetime(2026, 12, 8, 12, 40, tzinfo=IST),
        ignore_time_gate=False,
    )
    assert alert is not None
    assert alert.metrics["golden_goose_sleeve"] == "S1_0DTE_BO_EMA"
    assert alert.metrics["strategy_type"] == "BULL_CALL_SPREAD"
    assert alert.metrics["sl_debit_frac"] == 0.40
    assert alert.metrics["tp_debit_mult"] == 1.20
    assert alert.metrics["spot_trail_ema20"] > 0
    assert alert.metrics["spot_trail_bars"] == 3

    # Rejected outside 12:35..13:55 window on 0DTE (e.g., 14:05 IST)
    ts_late = pd.date_range("2026-12-08 09:15", "2026-12-08 14:05", freq="5min", tz=IST)
    df_late = pd.DataFrame(
        {
            "open": np.linspace(25000, 25150, len(ts_late)),
            "high": np.linspace(25010, 25160, len(ts_late)),
            "low": np.linspace(24995, 25145, len(ts_late)),
            "close": np.linspace(25005, 25155, len(ts_late)),
            "volume": 20_000.0,
        },
        index=ts_late,
    )
    assert (
        detect_afternoon_thrust(
            symbol="NIFTY",
            df_5m=df_late,
            ltp=25155.0,
            vwap=25080.0,
            rvol=1.6,
            ref_time=datetime(2026, 12, 8, 14, 5, tzinfo=IST),
            ignore_time_gate=False,
        )
        is None
    )


def test_s2_pm_pullback_credit_and_dte_vrp_guards():
    from engine.detectors.initial_balance import detect_initial_balance_setups

    # Simulate 2026-12-06 (Sunday/holiday test timestamp) targeting 2026-12-08 expiry -> DTE = 2
    ts = pd.date_range("2026-12-06 09:15", "2026-12-06 12:35", freq="5min", tz=IST)
    rows = []
    for i, t in enumerate(ts):
        if i < 12:
            # 09:15-10:15 IB inside [24950, 25020]
            o, h, l, c = (
                24980.0,
                25020.0 if i == 5 else 25000.0,
                24950.0 if i == 2 else 24965.0,
                24990.0,
            )
        elif i < len(ts) - 1:
            base = 25030.0 + (i - 12) * 3.0
            o, h, l, c = base, base + 6.0, base - 4.0, base + 4.0
        else:
            # Final bar: dips to kiss EMA20 from above and closes bullish > IB high
            o, h, l, c = 25080.0, 25105.0, 25040.0, 25100.0
        rows.append(
            {"timestamp": t, "open": o, "high": h, "low": l, "close": c, "volume": 15_000.0}
        )
    df_5m = pd.DataFrame(rows)
    df_daily = _make_daily_prior("2026-12-05", close_px=24960.0)
    chain_rich_vrp = _make_option_chain(sym="NIFTY", spot=25100.0, expiry="2026-12-08", iv=24.0)

    alerts = detect_initial_balance_setups(
        symbol="NIFTY",
        spot=25100.0,
        df_5m=df_5m,
        chain=chain_rich_vrp,
        ref_time=datetime(2026, 12, 6, 12, 35, tzinfo=IST),
        df_daily=df_daily,
    )
    s2_hits = [a for a in alerts if (a.metrics or {}).get("golden_goose_sleeve") == "S2_PM_PB_CR"]
    assert len(s2_hits) == 1
    s2 = s2_hits[0]
    assert s2.metrics["strategy"] == "BULL_PUT_SPREAD"
    assert s2.metrics["dte"] == 2
    assert s2.metrics["vrp"] > 0

    # DTE == 1 must be strictly rejected
    chain_dte1 = _make_option_chain(sym="NIFTY", spot=25100.0, expiry="2026-12-07", iv=24.0)
    dte1_alerts = detect_initial_balance_setups(
        symbol="NIFTY",
        spot=25100.0,
        df_5m=df_5m,
        chain=chain_dte1,
        ref_time=datetime(2026, 12, 6, 12, 35, tzinfo=IST),
        df_daily=df_daily,
    )
    assert not any(
        (a.metrics or {}).get("golden_goose_sleeve") == "S2_PM_PB_CR" for a in dte1_alerts
    )

    # VRP <= 0 must be strictly rejected
    chain_low_iv = _make_option_chain(sym="NIFTY", spot=25100.0, expiry="2026-12-08", iv=2.0)
    low_vrp_alerts = detect_initial_balance_setups(
        symbol="NIFTY",
        spot=25100.0,
        df_5m=df_5m,
        chain=chain_low_iv,
        ref_time=datetime(2026, 12, 6, 12, 35, tzinfo=IST),
        df_daily=df_daily,
    )
    assert not any(
        (a.metrics or {}).get("golden_goose_sleeve") == "S2_PM_PB_CR" for a in low_vrp_alerts
    )

    # MIDCPNIFTY must be excluded from S2_PM_PB_CR
    midcp_alerts = detect_initial_balance_setups(
        symbol="MIDCPNIFTY",
        spot=25100.0,
        df_5m=df_5m,
        chain=chain_rich_vrp,
        ref_time=datetime(2026, 12, 6, 12, 35, tzinfo=IST),
        df_daily=df_daily,
    )
    assert not any(
        (a.metrics or {}).get("golden_goose_sleeve") == "S2_PM_PB_CR" for a in midcp_alerts
    )


def test_s3_iron_fly_and_s4_nse_iron_condor_mutual_exclusion():
    from engine.detection_context import DetectionContext
    from engine.detectors.defined_risk_neutral import detect_defined_risk_neutral

    ts = pd.date_range("2026-12-08 09:15", "2026-12-08 10:25", freq="5min", tz=IST)
    df_5m = pd.DataFrame(
        {
            "open": 25000.0,
            "high": 25035.0,
            "low": 24970.0,
            "close": 25005.0,
            "volume": 10_000.0,
        },
        index=ts,
    )
    df_daily = _make_daily_prior("2026-12-07", close_px=25000.0)  # prior range ~ [24875, 25125]
    chain_pos = _make_option_chain(
        sym="NIFTY", spot=25005.0, expiry="2026-12-08", iv=22.0, pos_gex=True
    )

    ctx_s3 = DetectionContext(
        symbol="NFO:NIFTY",
        canonical_symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        ltp=25005.0,
        prev_close=25000.0,
        candles_5m=df_5m,
        candles_15m=df_5m,
        candles_daily=df_daily,
        option_chain=chain_pos,
        vix=14.0,
        timestamp=datetime(2026, 12, 8, 10, 20, tzinfo=IST),
    )
    a3 = detect_defined_risk_neutral(ctx_s3, ref_time=ctx_s3.timestamp)
    assert a3 is not None
    assert a3.metrics["golden_goose_sleeve"] == "S3_0DTE_GEX_FLY"
    assert a3.metrics["strategy"] == "IRON_FLY"
    assert a3.metrics["sl_credit_frac"] == 0.30
    assert a3.metrics["tp_credit_frac"] == 0.38

    # Negative GEX on NIFTY -> falls cleanly to mutually exclusive S4_0DTE_CONDOR_COMB
    chain_neg = _make_option_chain(
        sym="NIFTY", spot=25005.0, expiry="2026-12-08", iv=22.0, pos_gex=False
    )
    ctx_s4 = DetectionContext(
        symbol="NFO:NIFTY",
        canonical_symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        ltp=25005.0,
        prev_close=25000.0,
        candles_5m=df_5m,
        candles_15m=df_5m,
        candles_daily=df_daily,
        option_chain=chain_neg,
        vix=14.0,
        timestamp=datetime(2026, 12, 8, 10, 20, tzinfo=IST),
    )
    a4 = detect_defined_risk_neutral(ctx_s4, ref_time=ctx_s4.timestamp)
    assert a4 is not None
    assert a4.metrics["golden_goose_sleeve"] == "S4_0DTE_CONDOR_COMB"
    assert a4.metrics["strategy"] == "IRON_CONDOR"
    assert a4.metrics["sl_credit_frac"] == 0.45
    assert a4.metrics["tp_credit_frac"] == 0.60

    # Negative GEX on SENSEX must NOT emit S4 (BFO exclusion), whereas VIX > 22 also blocks legacy
    chain_sx_neg = _make_option_chain(
        sym="SENSEX", spot=82000.0, expiry="2026-12-08", iv=25.0, pos_gex=False
    )
    df_5m_sx = pd.DataFrame(
        {"open": 82000.0, "high": 82100.0, "low": 81900.0, "close": 82010.0, "volume": 5000.0},
        index=ts,
    )
    ctx_sx = DetectionContext(
        symbol="BFO:SENSEX",
        canonical_symbol="SENSEX",
        exchange="BFO",
        segment="FNO_INDEX",
        ltp=82010.0,
        prev_close=81500.0,
        candles_5m=df_5m_sx,
        candles_15m=df_5m_sx,
        candles_daily=_make_daily_prior("2026-12-07", close_px=81500.0),
        option_chain=chain_sx_neg,
        vix=23.0,
        timestamp=datetime(2026, 12, 8, 10, 20, tzinfo=IST),
    )
    assert detect_defined_risk_neutral(ctx_sx, ref_time=ctx_sx.timestamp) is None


def test_paper_shadow_executor_multileg_spread_and_spot_trail_exit(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "pse_gg"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    ol.close_orders_db()
    exe = PaperShadowExecutor(state_path=tmp_path / "pse_gg_state.json")
    try:
        spread_dict = {
            "strategy_name": "BULL_CALL_SPREAD",
            "lot_size": 75,
            "flow_type": "NET_DEBIT",
            "sl_debit_frac": 0.40,
            "tp_debit_mult": 1.20,
            "spot_trail_ema20": 25050.0,
            "golden_goose_sleeve": "S1_0DTE_BO_EMA",
            "pricing_provenance": "BS_SYNTHETIC_ESTIMATE",
            "legs": [
                {
                    "symbol": "NFO:NIFTY26DEC25000CE",
                    "side": "BUY",
                    "quantity": 150,
                    "premium": 120.0,
                },
                {
                    "symbol": "NFO:NIFTY26DEC25150CE",
                    "side": "SELL",
                    "quantity": 150,
                    "premium": 50.0,
                },
            ],
        }
        alert = SimpleNamespace(
            alert_id="aa-afternoon-thrust-nifty-bull-20261208",
            symbol="NIFTY",
            exchange="NFO",
            direction="BULLISH",
            stage="IGNITED",
            is_invalidated=False,
            is_expired=False,
            environment="LIVE",
            is_live=True,
            confidence=86,
            lot_size=150,
            underlying_spot=25080.0,
            metrics={"golden_goose_sleeve": "S1_0DTE_BO_EMA", "hedged_spread": spread_dict},
            actionable_plan={"hedged_spread": spread_dict},
        )
        entry_quotes = {
            "NFO:NIFTY26DEC25000CE": SimpleNamespace(last_price=120.0, bid=119.5, ask=120.5),
            "NFO:NIFTY26DEC25150CE": SimpleNamespace(last_price=50.0, bid=49.5, ask=50.5),
        }
        with patch.object(exe, "_resolve_account_id", return_value="FAK96230"):
            res = exe.maybe_execute_entry(alert, quotes_map=entry_quotes)
        assert res is not None
        assert res["flow_type"] == "NET_DEBIT"
        assert len(res["legs"]) == 2
        assert abs(res["entry_mark"] - 71.0) < 1e-6

        # Fail closed when synthetic leg lacks real option strike/quotes
        synth_bad = SimpleNamespace(
            **{
                **alert.__dict__,
                "alert_id": "aa-bad-synth",
                "actionable_plan": {
                    "hedged_spread": {
                        "strategy_name": "BULL_CALL_SPREAD",
                        "lot_size": 75,
                        "legs": [
                            {"symbol": "NIFTY", "side": "BUY", "quantity": 75, "premium": 100.0}
                        ],
                    }
                },
            }
        )
        assert exe.maybe_execute_entry(synth_bad) is None

        # Missing leg quote on exit MUST skip (not fall back to frozen entry fill)
        with patch("market.quotes.get_quote", return_value={}):
            missing_exits = exe.manage_open_positions(
                alerts_by_id={alert.alert_id: alert},
                quotes_map={"NIFTY": SimpleNamespace(last_price=25035.0)},
                now_dt=datetime(2026, 12, 8, 13, 20, tzinfo=IST),
            )
        assert missing_exits == []

        # Ratchet live 5m EMA20 upward (25060 > 25050), then Spot at 25055 triggers SPOT_TRAIL
        exit_quotes = {
            "NIFTY": SimpleNamespace(last_price=25055.0),
            "NFO:NIFTY26DEC25000CE": SimpleNamespace(last_price=112.0, bid=111.5, ask=112.5),
            "NFO:NIFTY26DEC25150CE": SimpleNamespace(last_price=46.0, bid=45.5, ask=46.5),
        }
        with patch("engine.paper_shadow_executor._resolve_live_ema20", return_value=25060.0):
            exits = exe.manage_open_positions(
                alerts_by_id={alert.alert_id: alert},
                quotes_map=exit_quotes,
                now_dt=datetime(2026, 12, 8, 13, 25, tzinfo=IST),
            )
        assert len(exits) == 1
        assert exits[0]["reason"] == "SPOT_TRAIL"
        assert len(exits[0]["legs"]) == 2
        from engine.paper_shadow_executor import collect_spread_leg_symbols

        assert collect_spread_leg_symbols(alert) == [
            "NFO:NIFTY26DEC25000CE",
            "NFO:NIFTY26DEC25150CE",
        ]
        tco = summarize_execution_tco(account_id="FAK96230", mode="PAPER")
        assert tco["trade_count"] == 4
    finally:
        ol.close_orders_db()


def test_meta_model_outcomes_already_net_of_cost_no_double_deduct():
    from alpha.meta_model import score_sleeve_with_lgbm, train_lgbm_purged_meta_model

    rng = np.random.default_rng(42)
    n_obs = 240
    base_ts = pd.date_range("2026-01-01 12:00", periods=n_obs, freq="1D")
    recs = []
    for i in range(n_obs):
        vrp = float(rng.uniform(-4.0, 9.0))
        rvol = float(rng.uniform(0.5, 2.8))
        lead = float(rng.uniform(-1.5, 1.5))
        win_sig = (rvol > 1.4 and lead > 0.1) or (vrp > 4.0 and rvol > 1.2)
        is_win = rng.random() < (0.85 if win_sig else 0.20)
        recs.append(
            {
                "timestamp": base_ts[i].isoformat(),
                "features": {
                    "vrp": vrp,
                    "tod_rvol": rvol,
                    "constituent_lead_impulse": lead,
                    "rv_20": 13.0,
                    "dte": 2.0,
                },
                "net_r": 0.65 if is_win else -0.95,
            }
        )
    art = train_lgbm_purged_meta_model(
        recs, n_splits=4, purge_bars=3, embargo_bars=3, outcomes_already_net_of_cost=True
    )
    assert art.outcomes_already_net_of_cost is True
    ok = score_sleeve_with_lgbm(
        {"vrp": 7.5, "tod_rvol": 2.2, "constituent_lead_impulse": 0.9, "rv_20": 13.0, "dte": 2.0},
        artifact=art,
        entry_price=40.0,
        lot_size=225,
        risk_inr_per_lot=8500.0,
        budget_lots=6,
    )
    assert ok.status == "CALIBRATED"
    assert ok.cost_gate_passed is True
    assert ok.recommended_lots >= 1

    # Extreme cost overload (risk_inr_per_lot=50) still fails closed cleanly
    blocked = score_sleeve_with_lgbm(
        {"vrp": 7.5, "tod_rvol": 1.8, "rv_20": 13.0, "dte": 2.0},
        artifact=art,
        entry_price=500.0,
        lot_size=500,
        risk_inr_per_lot=50.0,
    )
    assert blocked.cost_gate_passed is False
    assert blocked.recommended_lots == 0


def test_buy_wings_l2_depth_and_no_0dte_legacy_fallthrough():
    from engine.detection_context import DetectionContext
    from engine.detectors.defined_risk_neutral import detect_defined_risk_neutral

    ts = pd.date_range("2026-12-08 09:15", "2026-12-08 10:25", freq="5min", tz=IST)
    df_5m = pd.DataFrame(
        {
            "open": 25000.0,
            "high": 25035.0,
            "low": 24970.0,
            "close": 25005.0,
            "volume": 10_000.0,
        },
        index=ts,
    )
    df_daily = _make_daily_prior("2026-12-07", close_px=25000.0)

    # 1. Wide/illiquid BUY wing (best_bid=1, best_ask=30 -> >15% spread) must fail closed
    wide_chain = _make_option_chain(
        sym="NIFTY", spot=25005.0, expiry="2026-12-08", iv=22.0, pos_gex=True
    )
    for c in wide_chain:
        if abs(c.strike - 25005.0) >= 100.0:
            c.best_bid = 1.0
            c.best_ask = 30.0
    ctx_wide = DetectionContext(
        symbol="NFO:NIFTY",
        canonical_symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        ltp=25005.0,
        prev_close=25000.0,
        candles_5m=df_5m,
        candles_15m=df_5m,
        candles_daily=df_daily,
        option_chain=wide_chain,
        vix=14.0,
        timestamp=datetime(2026, 12, 8, 10, 20, tzinfo=IST),
    )
    assert detect_defined_risk_neutral(ctx_wide, ref_time=ctx_wide.timestamp) is None

    # 2. Clean L2 depth via fyers_tbt_manager prices BUY wings at L2 ask cleanly
    no_ba_chain = _make_option_chain(
        sym="NIFTY", spot=25005.0, expiry="2026-12-08", iv=22.0, pos_gex=True
    )
    for c in no_ba_chain:
        c.best_bid = None
        c.best_ask = None

    def _fake_tbt_depth(sym_arg: str):
        for c in wide_chain:
            if c.symbol == sym_arg:
                px = float(c.last_price)
                return {
                    "bids": [{"price": round(px - 0.5, 2), "qty": 500}],
                    "asks": [{"price": round(px + 0.75, 2), "qty": 500}],
                }
        return None

    ctx_tbt = DetectionContext(
        symbol="NFO:NIFTY",
        canonical_symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        ltp=25005.0,
        prev_close=25000.0,
        candles_5m=df_5m,
        candles_15m=df_5m,
        candles_daily=df_daily,
        option_chain=no_ba_chain,
        vix=14.0,
        timestamp=datetime(2026, 12, 8, 10, 20, tzinfo=IST),
    )
    with patch("market.fyers_tbt_manager.fyers_tbt_manager.get_depth", side_effect=_fake_tbt_depth):
        a3_l2 = detect_defined_risk_neutral(ctx_tbt, ref_time=ctx_tbt.timestamp)
    assert a3_l2 is not None
    assert a3_l2.metrics["golden_goose_sleeve"] == "S3_0DTE_GEX_FLY"
    assert a3_l2.metrics["hedged_spread"]["buy_wings_l2_clean"] is True
    buy_legs = [l for l in a3_l2.metrics["hedged_spread"]["legs"] if l["side"] == "BUY"]
    assert len(buy_legs) == 2
    for bl in buy_legs:
        matched_c = next(c for c in no_ba_chain if c.symbol == bl["symbol"])
        assert bl["premium"] == round(matched_c.last_price + 0.75, 2)

    # 3. SENSEX negative GEX with low VIX (14.0) at 10:20 must NOT fall through to legacy IC
    chain_sx_neg = _make_option_chain(
        sym="SENSEX", spot=82000.0, expiry="2026-12-08", iv=22.0, pos_gex=False
    )
    df_5m_sx = pd.DataFrame(
        {"open": 82000.0, "high": 82080.0, "low": 81920.0, "close": 82010.0, "volume": 5000.0},
        index=ts,
    )
    ctx_sx_low_vix = DetectionContext(
        symbol="BFO:SENSEX",
        canonical_symbol="SENSEX",
        exchange="BFO",
        segment="FNO_INDEX",
        ltp=82010.0,
        prev_close=82000.0,
        candles_5m=df_5m_sx,
        candles_15m=df_5m_sx,
        candles_daily=_make_daily_prior("2026-12-07", close_px=82000.0),
        option_chain=chain_sx_neg,
        vix=14.0,
        timestamp=datetime(2026, 12, 8, 10, 20, tzinfo=IST),
    )
    assert detect_defined_risk_neutral(ctx_sx_low_vix, ref_time=ctx_sx_low_vix.timestamp) is None


def test_s2_uses_022d_008d_and_rejects_unclean_quotes():
    from engine.detectors.initial_balance import detect_initial_balance_setups

    ts = pd.date_range("2026-12-06 09:15", "2026-12-06 12:35", freq="5min", tz=IST)
    rows = []
    for i, t in enumerate(ts):
        if i < 12:
            o, h, l, c = (
                24980.0,
                25020.0 if i == 5 else 25000.0,
                24950.0 if i == 2 else 24965.0,
                24990.0,
            )
        elif i < len(ts) - 1:
            base = 25030.0 + (i - 12) * 3.0
            o, h, l, c = base, base + 6.0, base - 4.0, base + 4.0
        else:
            o, h, l, c = 25080.0, 25105.0, 25040.0, 25100.0
        rows.append(
            {"timestamp": t, "open": o, "high": h, "low": l, "close": c, "volume": 15_000.0}
        )
    df_5m = pd.DataFrame(rows)
    df_daily = _make_daily_prior("2026-12-05", close_px=24960.0)
    chain_clean = _make_option_chain(sym="NIFTY", spot=25100.0, expiry="2026-12-08", iv=24.0)

    alerts = detect_initial_balance_setups(
        symbol="NIFTY",
        spot=25100.0,
        df_5m=df_5m,
        chain=chain_clean,
        ref_time=datetime(2026, 12, 6, 12, 35, tzinfo=IST),
        df_daily=df_daily,
    )
    s2 = next(a for a in alerts if (a.metrics or {}).get("golden_goose_sleeve") == "S2_PM_PB_CR")
    legs = s2.metrics["hedged_spread"]["legs"]
    sell_leg = next(l for l in legs if l["side"] == "SELL")
    buy_leg = next(l for l in legs if l["side"] == "BUY")
    sell_c = next(c for c in chain_clean if c.symbol == sell_leg["symbol"])
    buy_c = next(c for c in chain_clean if c.symbol == buy_leg["symbol"])
    assert abs(abs(sell_c.delta) - 0.22) <= 0.08
    assert abs(abs(buy_c.delta) - 0.08) <= 0.08

    # Unclean/missing bid-ask quotes on spread legs must reject S2
    chain_unclean = _make_option_chain(sym="NIFTY", spot=25100.0, expiry="2026-12-08", iv=24.0)
    for c in chain_unclean:
        c.best_bid = 0.0
        c.best_ask = 0.0
    unclean_alerts = detect_initial_balance_setups(
        symbol="NIFTY",
        spot=25100.0,
        df_5m=df_5m,
        chain=chain_unclean,
        ref_time=datetime(2026, 12, 6, 12, 35, tzinfo=IST),
        df_daily=df_daily,
    )
    assert not any(
        (a.metrics or {}).get("golden_goose_sleeve") == "S2_PM_PB_CR" for a in unclean_alerts
    )


def test_s1_3bar_ema20_trailing_logic(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "pse_3bar"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    ol.close_orders_db()
    exe = PaperShadowExecutor(state_path=tmp_path / "pse_3bar_state.json")
    try:
        spread_dict = {
            "strategy_name": "BULL_CALL_SPREAD",
            "lot_size": 75,
            "flow_type": "NET_DEBIT",
            "sl_debit_frac": 0.40,
            "tp_debit_mult": 1.20,
            "spot_trail_ema20": 25050.0,
            "spot_trail_bars": 3,
            "golden_goose_sleeve": "S1_0DTE_BO_EMA",
            "pricing_provenance": "LIVE_CHAIN",
            "legs": [
                {
                    "symbol": "NFO:NIFTY26DEC25000CE",
                    "side": "BUY",
                    "quantity": 150,
                    "premium": 120.0,
                },
                {
                    "symbol": "NFO:NIFTY26DEC25150CE",
                    "side": "SELL",
                    "quantity": 150,
                    "premium": 50.0,
                },
            ],
        }
        alert = SimpleNamespace(
            alert_id="aa-afternoon-thrust-nifty-bull-3bar",
            symbol="NIFTY",
            exchange="NFO",
            direction="BULLISH",
            stage="IGNITED",
            is_invalidated=False,
            is_expired=False,
            environment="LIVE",
            is_live=True,
            confidence=86,
            lot_size=150,
            underlying_spot=25080.0,
            metrics={
                "golden_goose_sleeve": "S1_0DTE_BO_EMA",
                "spot_trail_bars": 3,
                "hedged_spread": spread_dict,
            },
            actionable_plan={"hedged_spread": spread_dict},
        )
        quotes = {
            "NFO:NIFTY26DEC25000CE": SimpleNamespace(last_price=120.0, bid=119.5, ask=120.5),
            "NFO:NIFTY26DEC25150CE": SimpleNamespace(last_price=50.0, bid=49.5, ask=50.5),
        }
        with patch.object(exe, "_resolve_account_id", return_value="FAK96230"):
            assert exe.maybe_execute_entry(alert, quotes_map=quotes) is not None

        # Only 2 of last 3 5m closes below EMA20 -> must NOT exit yet
        bars_2_below = [(25070.0, 25060.0), (25055.0, 25060.0), (25052.0, 25060.0)]
        with patch(
            "engine.paper_shadow_executor._resolve_live_ema20_bars", return_value=bars_2_below
        ):
            exits_hold = exe.manage_open_positions(
                alerts_by_id={alert.alert_id: alert},
                quotes_map=quotes,
                now_dt=datetime(2026, 12, 8, 13, 20, tzinfo=IST),
            )
        assert exits_hold == []

        # 3 consecutive 5m closes below EMA20 -> triggers SPOT_TRAIL
        bars_3_below = [(25058.0, 25060.0), (25055.0, 25060.0), (25052.0, 25060.0)]
        with patch(
            "engine.paper_shadow_executor._resolve_live_ema20_bars", return_value=bars_3_below
        ):
            exits_go = exe.manage_open_positions(
                alerts_by_id={alert.alert_id: alert},
                quotes_map=quotes,
                now_dt=datetime(2026, 12, 8, 13, 25, tzinfo=IST),
            )
        assert len(exits_go) == 1
        assert exits_go[0]["reason"] == "SPOT_TRAIL"
    finally:
        ol.close_orders_db()


def test_resolve_live_ema20_bars_ignores_pre_entry_bars_and_s1_fails_closed_without_live_chain(
    monkeypatch,
):
    from engine.detectors.afternoon_thrust import detect_afternoon_thrust
    from engine.paper_shadow_executor import _resolve_live_ema20_bars

    ts = pd.date_range("2026-12-08 11:00", periods=25, freq="5min", tz=IST)
    closes = [25000.0] * 22 + [25080.0, 25040.0, 25035.0]
    df_ram = pd.DataFrame({"close": closes}, index=ts)
    entry_iso = datetime(2026, 12, 8, 12, 50, 12, tzinfo=IST).isoformat()
    with patch("market.ohlcv_utils.get_fresh_ram_candles", return_value=df_ram):
        post_bars = _resolve_live_ema20_bars("NIFTY", exchange="NFO", after_iso=entry_iso)
    # Only the 12:50, 12:55, 13:00 bars (3 bars) remain; earlier pre-entry bars are excluded
    assert post_bars is not None
    assert len(post_bars) == 3

    # Production mode (no test env flags) must fail closed when live chain quotes are absent
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("DEPLOY_MODE", raising=False)
    ts_s1 = pd.date_range("2026-12-08 09:15", "2026-12-08 12:40", freq="5min", tz=IST)
    rows = []
    px = 25000.0
    for t in ts_s1:
        px += 1.0 if t.time() <= datetime.strptime("12:30", "%H:%M").time() else 35.0
        rows.append(
            {"open": px - 3.0, "high": px + 5.0, "low": px - 6.0, "close": px, "volume": 25_000.0}
        )
    df_s1 = pd.DataFrame(rows, index=ts_s1)
    with patch("engine.defined_risk_spreads._fetch_chain_safe", return_value=[]):
        assert (
            detect_afternoon_thrust(
                symbol="NIFTY",
                df_5m=df_s1,
                ltp=float(df_s1["close"].iloc[-1]),
                vwap=float(df_s1["close"].iloc[-1]) - 45.0,
                rvol=1.6,
                ref_time=datetime(2026, 12, 8, 12, 40, tzinfo=IST),
                ignore_time_gate=False,
            )
            is None
        )


def test_phase_h_illiquid_wing_lt_4_and_12pct_l2_spread_guard(monkeypatch):
    from engine.defined_risk_spreads import SpreadLeg, verify_spread_l2_quotes
    from engine.pretrade import validate_spread_pretrade

    monkeypatch.setenv("TRADING_MODE", "SIMULATE")

    bad_wing_spread = SimpleNamespace(
        legs=[
            SpreadLeg(
                symbol="NFO:NIFTY26D0825000CE",
                option_type="CE",
                strike=25000.0,
                side="SELL",
                premium=110.0,
                lot_size=75,
                quantity=75,
            ),
            SpreadLeg(
                symbol="NFO:NIFTY26D0825300CE",
                option_type="CE",
                strike=25300.0,
                side="BUY",
                premium=3.5,
                lot_size=75,
                quantity=75,
            ),
        ]
    )
    bad_chain = [
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825000CE",
            strike=25000.0,
            option_type="CE",
            last_price=110.0,
            best_bid=109.5,
            best_ask=110.5,
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825300CE",
            strike=25300.0,
            option_type="CE",
            last_price=3.5,
            best_bid=3.4,
            best_ask=3.6,
        ),
    ]
    ok_bad, reason_bad = verify_spread_l2_quotes(bad_wing_spread, bad_chain)
    assert ok_bad is False and "ILLIQUID_WING_LT_4" in reason_bad

    # Wide spread (> max(2.0, 12% of mid)) must also be rejected
    wide_chain = [
        bad_chain[0],
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825300CE",
            strike=25300.0,
            option_type="CE",
            last_price=10.0,
            best_bid=9.0,
            best_ask=11.5,  # width 2.5 > max(2.0, 1.23)
        ),
    ]
    wide_wing_spread = SimpleNamespace(
        legs=[
            SpreadLeg(
                symbol="NFO:NIFTY26D0825000CE",
                option_type="CE",
                strike=25000.0,
                side="SELL",
                premium=110.0,
                lot_size=75,
                quantity=75,
            ),
            SpreadLeg(
                symbol="NFO:NIFTY26D0825300CE",
                option_type="CE",
                strike=25300.0,
                side="BUY",
                premium=10.0,
                lot_size=75,
                quantity=75,
            ),
        ]
    )
    ok_w, _ = verify_spread_l2_quotes(wide_wing_spread, wide_chain)
    assert ok_w is False

    # Valid wing >= ₹4.0 and spread <= max(₹2.0, 12% of mid) passes
    good_wing_spread = SimpleNamespace(
        legs=[
            SpreadLeg(
                symbol="NFO:NIFTY26D0825000CE",
                option_type="CE",
                strike=25000.0,
                side="SELL",
                premium=110.0,
                lot_size=75,
                quantity=75,
            ),
            SpreadLeg(
                symbol="NFO:NIFTY26D0825300CE",
                option_type="CE",
                strike=25300.0,
                side="BUY",
                premium=4.5,
                lot_size=75,
                quantity=75,
            ),
        ]
    )
    good_chain = [
        bad_chain[0],
        SimpleNamespace(
            symbol="NFO:NIFTY26D0825300CE",
            strike=25300.0,
            option_type="CE",
            last_price=4.5,
            best_bid=4.3,
            best_ask=4.7,  # width 0.4 <= 2.0
        ),
    ]
    ok_g, reason_g = verify_spread_l2_quotes(good_wing_spread, good_chain)
    assert ok_g is True and reason_g == "OK"

    # Pre-trade guard rejects < ₹4.0 wings and > max(₹2.0, 12% mid) L2 spreads
    pt_bad = validate_spread_pretrade(
        legs=[
            SimpleNamespace(
                symbol="NFO:NIFTY26D0825000CE",
                option_type="CE",
                strike=25000.0,
                side="SELL",
                quantity=75,
                price=110.0,
                best_bid=109.5,
                best_ask=110.5,
            ),
            SimpleNamespace(
                symbol="NFO:NIFTY26D0825300CE",
                option_type="CE",
                strike=25300.0,
                side="BUY",
                quantity=75,
                price=3.5,
                best_bid=3.4,
                best_ask=3.6,
            ),
        ],
        underlying_spot=25000.0,
    )
    assert pt_bad.passed is False and pt_bad.gate == "spread_wing_liquidity"
    pt_wide = validate_spread_pretrade(
        legs=[
            SimpleNamespace(
                symbol="NFO:NIFTY26D0825000CE",
                option_type="CE",
                strike=25000.0,
                side="SELL",
                quantity=75,
                price=110.0,
                best_bid=109.5,
                best_ask=110.5,
            ),
            SimpleNamespace(
                symbol="NFO:NIFTY26D0825300CE",
                option_type="CE",
                strike=25300.0,
                side="BUY",
                quantity=75,
                price=10.0,
                best_bid=9.0,
                best_ask=11.5,
            ),
        ],
        underlying_spot=25000.0,
    )
    assert pt_wide.passed is False and pt_wide.gate == "spread_wing_liquidity"


def test_phase_h_buy_wings_first_short_legs_first_and_1455_squareoff(tmp_path, monkeypatch):
    from engine.risk_limits import RiskLimits

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "pse_order"))
    monkeypatch.setenv("RISK_DB_PATH", str(tmp_path / "risk.db"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    ol.close_orders_db()
    rl = RiskLimits()
    exe = PaperShadowExecutor(state_path=tmp_path / "pse_order_state.json", risk_limits_override=rl)
    try:
        # Deliberately pass SELL legs before BUY legs to test BUY-wings-first enforcement
        s3_spread = {
            "strategy_name": "IRON_FLY",
            "lot_size": 75,
            "flow_type": "NET_CREDIT",
            "sl_credit_frac": 0.30,
            "tp_credit_frac": 0.38,
            "golden_goose_sleeve": "S3_0DTE_GEX_FLY",
            "pricing_provenance": "LIVE_CHAIN",
            "legs": [
                {
                    "symbol": "NFO:NIFTY26D0825000CE",
                    "side": "SELL",
                    "quantity": 75,
                    "premium": 110.0,
                },
                {"symbol": "NFO:NIFTY26D0825300CE", "side": "BUY", "quantity": 75, "premium": 20.0},
            ],
        }
        s3_alert = SimpleNamespace(
            alert_id="aa-gex-fly-nifty-phaseh",
            symbol="NIFTY",
            exchange="NFO",
            direction="NEUTRAL",
            stage="IGNITED",
            is_invalidated=False,
            is_expired=False,
            environment="LIVE",
            is_live=True,
            confidence=85,
            lot_size=75,
            underlying_spot=25000.0,
            metrics={"golden_goose_sleeve": "S3_0DTE_GEX_FLY", "hedged_spread": s3_spread},
            actionable_plan={"hedged_spread": s3_spread},
        )
        quotes = {
            "NFO:NIFTY26D0825000CE": SimpleNamespace(last_price=110.0, bid=109.5, ask=110.5),
            "NFO:NIFTY26D0825300CE": SimpleNamespace(last_price=20.0, bid=19.8, ask=20.2),
        }
        with patch.object(exe, "_resolve_account_id", return_value="FAK96230"):
            res_entry = exe.maybe_execute_entry(s3_alert, quotes_map=quotes)
        assert res_entry is not None
        assert [lg["side"] for lg in res_entry["legs"]] == ["BUY", "SELL"]
        assert res_entry["legs"][0]["symbol"] == "NFO:NIFTY26D0825300CE"

        # Verify S3 exits at 14:55 IST (gamma pin-risk cutoff) with SHORT-legs-first unwind
        exits_1454 = exe.manage_open_positions(
            alerts_by_id={s3_alert.alert_id: s3_alert},
            quotes_map=quotes,
            now_dt=datetime(2026, 12, 8, 14, 54, tzinfo=IST),
        )
        assert exits_1454 == []

        exits_1455 = exe.manage_open_positions(
            alerts_by_id={s3_alert.alert_id: s3_alert},
            quotes_map=quotes,
            now_dt=datetime(2026, 12, 8, 14, 55, tzinfo=IST),
        )
        assert len(exits_1455) == 1
        assert exits_1455[0]["reason"] == "INTRADAY_SQUAREOFF"
        # Short leg (25000CE) is bought to close FIRST, long wing (25300CE) sold SECOND
        assert [lg["side"] for lg in exits_1455[0]["legs"]] == ["BUY", "SELL"]
        assert exits_1455[0]["legs"][0]["symbol"] == "NFO:NIFTY26D0825000CE"
    finally:
        ol.close_orders_db()


def test_phase_h_s1_gamma_defense_hook_and_gg4_session_budget(tmp_path, monkeypatch):
    from engine.risk_limits import RiskLimits

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "pse_gg4"))
    monkeypatch.setenv("RISK_DB_PATH", str(tmp_path / "risk_gg4.db"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    monkeypatch.setenv("GG4_MAX_DAILY_LOSS", "5000")
    ol.close_orders_db()
    rl = RiskLimits()
    exe = PaperShadowExecutor(state_path=tmp_path / "pse_gg4_state.json", risk_limits_override=rl)
    try:
        s3_spread = {
            "strategy_name": "IRON_FLY",
            "lot_size": 75,
            "flow_type": "NET_CREDIT",
            "sl_credit_frac": 0.30,
            "tp_credit_frac": 0.38,
            "golden_goose_sleeve": "S3_0DTE_GEX_FLY",
            "pricing_provenance": "LIVE_CHAIN",
            "legs": [
                {"symbol": "NFO:NIFTY26D0825300CE", "side": "BUY", "quantity": 75, "premium": 20.0},
                {
                    "symbol": "NFO:NIFTY26D0825000CE",
                    "side": "SELL",
                    "quantity": 75,
                    "premium": 110.0,
                },
            ],
        }
        s3_alert = SimpleNamespace(
            alert_id="aa-s3-nifty-defense",
            symbol="NIFTY",
            exchange="NFO",
            direction="NEUTRAL",
            stage="IGNITED",
            is_invalidated=False,
            is_expired=False,
            environment="LIVE",
            is_live=True,
            confidence=85,
            lot_size=75,
            underlying_spot=25000.0,
            metrics={"golden_goose_sleeve": "S3_0DTE_GEX_FLY", "hedged_spread": s3_spread},
            actionable_plan={"hedged_spread": s3_spread},
        )
        s1_spread = {
            "strategy_name": "BULL_CALL_SPREAD",
            "lot_size": 75,
            "flow_type": "NET_DEBIT",
            "sl_debit_frac": 0.40,
            "tp_debit_mult": 1.20,
            "golden_goose_sleeve": "S1_0DTE_BO_EMA",
            "pricing_provenance": "LIVE_CHAIN",
            "legs": [
                {"symbol": "NFO:NIFTY26D0825050CE", "side": "BUY", "quantity": 75, "premium": 95.0},
                {
                    "symbol": "NFO:NIFTY26D0825200CE",
                    "side": "SELL",
                    "quantity": 75,
                    "premium": 35.0,
                },
            ],
        }
        s1_alert = SimpleNamespace(
            alert_id="aa-s1-nifty-defense-1",
            symbol="NIFTY",
            exchange="NFO",
            direction="BULLISH",
            stage="IGNITED",
            is_invalidated=False,
            is_expired=False,
            environment="LIVE",
            is_live=True,
            confidence=88,
            lot_size=75,
            underlying_spot=25080.0,
            metrics={"golden_goose_sleeve": "S1_0DTE_BO_EMA", "hedged_spread": s1_spread},
            actionable_plan={"hedged_spread": s1_spread},
        )
        quotes = {
            "NFO:NIFTY26D0825000CE": SimpleNamespace(last_price=110.0, bid=109.5, ask=110.5),
            "NFO:NIFTY26D0825300CE": SimpleNamespace(last_price=20.0, bid=19.8, ask=20.2),
            "NFO:NIFTY26D0825050CE": SimpleNamespace(last_price=95.0, bid=94.5, ask=95.5),
            "NFO:NIFTY26D0825200CE": SimpleNamespace(last_price=35.0, bid=34.5, ask=35.5),
        }

        with patch.object(exe, "_resolve_account_id", return_value="FAK96230"):
            # Default OFF: S1 entry leaves S3 stop_loss untouched
            monkeypatch.setenv("GG4_S1_TIGHTENS_SHORT_VOL", "false")
            assert exe.maybe_execute_entry(s3_alert, quotes_map=quotes) is not None
            orig_sl = exe._open_positions[s3_alert.alert_id].stop_loss
            assert orig_sl > exe._open_positions[s3_alert.alert_id].entry_price

            # S1 entry when OFF keeps orig_sl
            assert exe.maybe_execute_entry(s1_alert, quotes_map=quotes) is not None
            assert exe._open_positions[s3_alert.alert_id].stop_loss == orig_sl

            # Duplicate S1 entry on same underlying NIFTY is blocked by session budget (cap=1)
            s1_dup = SimpleNamespace(**{**s1_alert.__dict__, "alert_id": "aa-s1-nifty-dup"})
            assert exe.maybe_execute_entry(s1_dup, quotes_map=quotes) is None

            # Enable GG4_S1_TIGHTENS_SHORT_VOL=true and trigger S1 on a second S3 -> tightens to breakeven
            exe._open_positions.pop(s1_alert.alert_id, None)
            s1_alert_2 = SimpleNamespace(
                **{**s1_alert.__dict__, "alert_id": "aa-s1-nifty-defense-2"}
            )
            monkeypatch.setenv("GG4_S1_TIGHTENS_SHORT_VOL", "true")
            assert exe.maybe_execute_entry(s1_alert_2, quotes_map=quotes) is not None
            s3_pos = exe._open_positions[s3_alert.alert_id]
            assert s3_pos.stop_loss == s3_pos.entry_price

            # Exit S1 at SL and verify RiskLimits still blocks re-entry for (S1_0DTE_BO_EMA, NIFTY, today)
            quotes_sl = dict(quotes)
            quotes_sl["NFO:NIFTY26D0825050CE"] = SimpleNamespace(
                last_price=50.0, bid=49.5, ask=50.5
            )
            quotes_sl["NFO:NIFTY26D0825200CE"] = SimpleNamespace(
                last_price=30.0, bid=29.5, ask=30.5
            )
            exits = exe.manage_open_positions(
                alerts_by_id={s1_alert_2.alert_id: s1_alert_2, s3_alert.alert_id: s3_alert},
                quotes_map=quotes_sl,
                now_dt=datetime(2026, 12, 8, 13, 30, tzinfo=IST),
            )
            assert any(e["reason"] == "SL_HIT" for e in exits)
            today_iso = "2026-12-08"
            ok_reentry, reason_reentry = rl.check_gg4_session_budget(
                sleeve="S1_0DTE_BO_EMA",
                underlying="NIFTY",
                session_date=today_iso,
                account_id="FAK96230",
                mode="PAPER",
            )
            assert ok_reentry is False and "GG4_SESSION_BUDGET_CAP" in reason_reentry

            # Portfolio daily loss lock blocks ALL GG4 sleeves once combined loss <= -GG4_MAX_DAILY_LOSS
            rl.record_trade(
                symbol="NIFTY26D0825000PE",
                action="SELL",
                quantity=75,
                price=10.0,
                pnl=-6000.0,
                account_id="FAK96230",
                mode="PAPER",
                sleeve="S2_PM_PB_CR",
                underlying="NIFTY",
                session_date=today_iso,
            )
            ok_loss_lock, reason_loss = rl.check_gg4_session_budget(
                sleeve="S4_0DTE_CONDOR_COMB",
                underlying="BANKNIFTY",
                session_date=today_iso,
                account_id="FAK96230",
                mode="PAPER",
            )
            assert ok_loss_lock is False and "GG4_PORTFOLIO_DAILY_LOSS_LOCK" in reason_loss
    finally:
        ol.close_orders_db()


def test_alpha_vrp_imports_without_lightgbm_and_warm_index_context_populates_15m_and_day():
    import subprocess
    import sys
    from unittest.mock import MagicMock

    # 1. Verify alpha.vrp imports cleanly even when lightgbm is blocked/absent
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['lightgbm'] = None; "
            "from alpha.vrp import compute_realized_vol_20d; "
            "assert callable(compute_realized_vol_20d)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # 2. Verify warm_index_cycle_context populates :5m, :15m (resampled), and :day (EOD cache)
    from engine.pipeline.universe_scheduler import warm_index_cycle_context

    idx_5m = pd.date_range("2026-12-10 09:15", periods=36, freq="5min", tz=IST)
    df_5m = pd.DataFrame(
        {
            "open": np.linspace(25000.0, 25100.0, 36),
            "high": np.linspace(25010.0, 25110.0, 36),
            "low": np.linspace(24990.0, 25090.0, 36),
            "close": np.linspace(25005.0, 25105.0, 36),
            "volume": [1000.0] * 36,
        },
        index=idx_5m,
    )
    df_daily = _make_daily_prior("2026-12-10", close_px=25000.0)
    chains_map: dict = {}
    ohlcv_map: dict = {}
    mock_ocm = MagicMock()
    mock_ocm.get_cached_chain.return_value = [{"symbol": "NFO:NIFTY26DEC25000CE"}]
    with (
        patch("market.oc_manager.get_oc_manager", return_value=mock_ocm),
        patch("engine.eod_store.get_cached_ohlcv_batch", return_value={"NIFTY": df_daily}),
    ):
        warm_index_cycle_context(
            ["NIFTY"],
            chains_map=chains_map,
            ohlcv_map=ohlcv_map,
            resolve_exchange_fn=lambda _: "NSE",
            get_index_ohlcv_fn=lambda *a, **kw: df_5m,
        )
    assert "NIFTY:5m" in ohlcv_map
    assert "NIFTY:15m" in ohlcv_map and len(ohlcv_map["NIFTY:15m"]) >= 10
    assert "NIFTY:day" in ohlcv_map and ohlcv_map["NIFTY:day"] is df_daily

    # 3. Verify resolve_detector_daily_and_chain resolves index daily bars from EOD cache even when ohlcv_map != None
    from engine.detection_context import resolve_detector_daily_and_chain

    with (
        patch("market.oc_manager.get_oc_manager", return_value=mock_ocm),
        patch("engine.eod_store.get_cached_ohlcv_batch", return_value={"NIFTY": df_daily}),
    ):
        resolved_d, _ = resolve_detector_daily_and_chain(
            "NIFTY", "NIFTY", "NSE", is_idx=True, ohlcv_map={}, chains_map={}
        )
    assert resolved_d is df_daily


def test_s1_0dte_bo_ema_passes_tier1_sanity_without_rvol_veto():
    from engine.alert_model import AutoAlert
    from engine.alert_scrutiny import alert_scrutiny_auditor

    s1 = AutoAlert(
        alert_id="aa-afternoon-thrust-nifty-bull-1300-20261211",
        alert_type="AFTERNOON_THRUST",
        stage="IGNITED",
        symbol="NIFTY",
        exchange="NFO",
        direction="BULLISH",
        derivative_type="SPREAD",
        preferred_vehicle="SPREAD_ONLY",
        headline="test",
        summary="test",
        ltp=100.0,
        trigger_level=100.0,
        target_level=160.0,
        stop_loss=60.0,
        no_chase_boundary=25750.0,
        strike=25700.0,
        option_type="CE",
        contract_symbol="NSE:NIFTY26DEC25700CE",
        expiry_date="2026-12-15",
        lot_size=130,
        underlying_spot=25700.0,
        option_premium=100.0,
        is_live=True,
        environment="LIVE",
        confidence=86,
        segment="FNO_INDEX",
        actionable_plan={
            "golden_goose_sleeve": "S1_0DTE_BO_EMA",
            "preferred_vehicle": "SPREAD_ONLY",
            "hedged_spread": {
                "legs": [
                    {"symbol": "A", "side": "BUY", "quantity": 130, "premium": 100.0},
                    {"symbol": "B", "side": "SELL", "quantity": 130, "premium": 40.0},
                ]
            },
        },
        metrics={
            "golden_goose_sleeve": "S1_0DTE_BO_EMA",
            "calibration_tier": "GOLDEN_GOOSE_VERIFIED",
            "dte": 0,
            "signals": ["AFTERNOON_THRUST", "S1_0DTE_BO_EMA", "VWAP_BREAKOUT"],
            "vwap": 25650.0,
            "underlying_spot": 25700.0,
            "target_1": 160.0,
            "target_2": 200.0,
        },
    )
    ok, reason, _ = alert_scrutiny_auditor.verify_tier1_sanity(s1)
    assert ok is True, reason
