"""Patch J regression tests: S1 target hierarchy/no-fallthrough, S2 trading DTE, GG4_DECISION_TRACE, and allowlist enforcement."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from config.constants import IST
import engine.cusum_watchdog as cw_mod
from engine.gg4_trace import reset_gg4_trace_cache
import engine.order_lifecycle as ol
import engine.paper_shadow_executor as pse_mod
from engine.shadow_evaluator import shadow_candidate_evaluator
from engine.telemetry import clear_telemetry, get_recent_events
from storage.state_db import summarize_execution_tco


def _make_daily_prior(end_date: str = "2026-12-09", close_px: float = 25900.0) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=30)
    rng = np.random.default_rng(7)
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


def _make_chain(
    *,
    sym: str,
    spot: float,
    expiry: str,
    iv: float = 24.0,
    step: float = 50.0,
    pos_gex: bool = True,
) -> list[SimpleNamespace]:
    chain: list[SimpleNamespace] = []
    atm = round(spot / step) * step
    for offset in range(-8, 9):
        k = atm + offset * step
        for ot in ("CE", "PE"):
            itm = max(0.0, (spot - k) if ot == "CE" else (k - spot))
            tv = max(6.0, (0.0048 * spot) * np.exp(-abs(k - spot) / (4.5 * step)))
            px = round(itm + tv, 2)
            raw_d = (
                max(0.04, min(0.95, 0.50 + (spot - k) / (9.0 * step)))
                if ot == "CE"
                else -max(0.04, min(0.95, 0.50 + (k - spot) / (9.0 * step)))
            )
            exch = "BFO" if sym in ("SENSEX", "BANKEX") else "NFO"
            chain.append(
                SimpleNamespace(
                    symbol=f"{exch}:{sym}26DEC{int(k)}{ot}",
                    strike=float(k),
                    option_type=ot,
                    last_price=px,
                    best_bid=round(px - 0.5, 2),
                    best_ask=round(px + 0.5, 2),
                    expiry=expiry,
                    iv=float(iv),
                    gamma=0.0012,
                    delta=float(raw_d),
                    oi=800_000 if (ot == "CE" and pos_gex) else 200_000,
                    volume=50_000,
                )
            )
    return chain


def _make_s1_df(
    day: str = "2026-12-10", *, bull: bool = True, base: float = 84500.0
) -> pd.DataFrame:
    ts = pd.date_range(f"{day} 09:15", f"{day} 13:30", freq="5min", tz=IST)
    rows = []
    px = base
    for i, t in enumerate(ts):
        if i < len(ts) - 1:
            px += 1.0 if bull else -1.0
        else:
            px += 45.0 if bull else -45.0
        rows.append(
            {
                "open": px - (5.0 if bull else -5.0),
                "high": px + 8.0,
                "low": px - 8.0,
                "close": px,
                "volume": 25_000.0,
            }
        )
    return pd.DataFrame(rows, index=ts)


def test_s1_monotonic_target_hierarchy_bull_and_bear_and_tight_width():
    from engine.detectors.afternoon_thrust import _try_s1_0dte_afternoon_breakout
    from engine.defined_risk_spreads import DefinedRiskSpread, SpreadLeg

    reset_gg4_trace_cache()
    # Tight-width vertical spread where debit (75) * 1.45 > width (100) must clamp strictly inside width
    for is_bull, strat, ot in (
        (True, "BULL_CALL_SPREAD", "CE"),
        (False, "BEAR_PUT_SPREAD", "PE"),
    ):
        df = _make_s1_df("2026-12-10", bull=is_bull, base=84500.0)
        ltp = float(df["close"].iloc[-1])
        vwap = ltp - 120.0 if is_bull else ltp + 120.0
        tight_spread = DefinedRiskSpread(
            strategy_name=strat,
            underlying="SENSEX",
            spot_price=ltp,
            lot_size=20,
            legs=[
                SpreadLeg(
                    symbol=f"BFO:SENSEX26D1084200{ot}",
                    option_type=ot,
                    strike=84200.0,
                    side="BUY",
                    premium=125.0,
                    quantity=40,
                    lot_size=20,
                    dte=0,
                    expiry="2026-12-10",
                ),
                SpreadLeg(
                    symbol=f"BFO:SENSEX26D1084300{ot}",
                    option_type=ot,
                    strike=84300.0,
                    side="SELL",
                    premium=50.0,
                    quantity=40,
                    lot_size=20,
                    dte=0,
                    expiry="2026-12-10",
                ),
            ],
            net_debit_or_credit=75.0 * 40,
            max_profit=25.0 * 40,
            max_loss=75.0 * 40,
            risk_reward_ratio=0.33,
            breakeven_points=[84275.0],
            capital_required=75.0 * 40,
            sentiment="BULLISH" if is_bull else "BEARISH",
            thesis="Test tight spread",
            pricing_provenance="LIVE_CHAIN",
            quoted_legs_count=2,
            buy_wings_l2_clean=True,
        )
        with (
            patch("engine.defined_risk_spreads._fetch_chain_safe", return_value=[]),
            patch("engine.option_resolver.resolve_option_contract", return_value=None),
            patch("market.indices.get_vix", return_value=14.5),
            patch(
                "engine.defined_risk_spreads.build_defined_risk_spread", return_value=tight_spread
            ),
        ):
            alert = _try_s1_0dte_afternoon_breakout(
                clean_sym="SENSEX",
                df_today=df,
                ltp=ltp,
                vwap=vwap,
                now_dt=datetime(2026, 12, 10, 13, 30, tzinfo=IST),
                ignore_time_gate=False,
                stock_lot_size=20,
            )
        assert alert is not None
        assert alert.metrics["strategy_type"] == strat
        t1 = float(alert.target_level)
        t2 = float(alert.metrics["target_2"])
        assert 0 < alert.stop_loss < alert.ltp < t1 < t2 <= 100.0
        ok, reason = alert.validate_data_integrity()
        assert ok, f"Data integrity failed for {strat}: {reason}"


def test_s1_20261210_sensex_replay_and_no_generic_fallthrough():
    from engine.detectors.afternoon_thrust import detect_afternoon_thrust

    reset_gg4_trace_cache()
    # Replay Thu 2026-12-10 (Sensex 0DTE) morning 84800..84215 -> 13:30 breakdown below 84215
    ts = pd.date_range("2026-12-10 09:15", "2026-12-10 13:30", freq="5min", tz=IST)
    rows = []
    for t in ts:
        if t.time() <= datetime.strptime("12:30", "%H:%M").time():
            c = 84600.0 if t.hour < 10 else 84260.0
            h = 84804.7 if t.time() == datetime.strptime("09:30", "%H:%M").time() else c + 15.0
            l = 84214.6 if t.time() == datetime.strptime("10:05", "%H:%M").time() else c - 15.0
        else:
            # Gradual slide to 84215 at 13:10, then breakdown at 13:30
            c = 84218.0 if t.minute < 25 else 84136.8
            h = c + 12.0
            l = c - 12.0
        rows.append({"open": c + 5.0, "high": h, "low": l, "close": c, "volume": 50_000.0})
    df = pd.DataFrame(rows, index=ts)

    chain = _make_chain(sym="SENSEX", spot=84136.8, expiry="2026-12-10", iv=14.6, step=100.0)
    with (
        patch("engine.defined_risk_spreads._fetch_chain_safe", return_value=chain),
        patch("engine.option_resolver.resolve_option_contract", return_value=None),
        patch("market.indices.get_vix", return_value=14.57),
    ):
        alert = detect_afternoon_thrust(
            symbol="SENSEX",
            df_5m=df,
            ltp=84136.8,
            vwap=84396.9,
            rvol=0.0,
            ref_time=datetime(2026, 12, 10, 13, 30, tzinfo=IST),
            ignore_time_gate=False,
        )
    assert alert is not None
    assert alert.metrics["golden_goose_sleeve"] == "S1_0DTE_BO_EMA"
    assert alert.metrics["strategy_type"] == "BEAR_PUT_SPREAD"
    assert 0 < alert.stop_loss < alert.ltp < alert.target_level < alert.metrics["target_2"] <= 300.0

    # When S1 abstains at 13:30 (e.g., no morning breakout), it MUST NOT fall through to generic AFTERNOON_THRUST
    df_flat = _make_s1_df("2026-12-10", bull=False, base=84500.0)
    df_flat.iloc[-1, df_flat.columns.get_loc("close")] = 84490.0  # inside morning range
    res_none = detect_afternoon_thrust(
        symbol="SENSEX",
        df_5m=df_flat,
        ltp=84490.0,
        vwap=84510.0,
        rvol=0.0,
        ref_time=datetime(2026, 12, 10, 13, 30, tzinfo=IST),
        ignore_time_gate=False,
    )
    assert res_none is None


def _make_s2_ib_pullback_df(day: str, *, base: float = 25900.0) -> pd.DataFrame:
    ts = pd.date_range(f"{day} 09:15", f"{day} 12:35", freq="5min", tz=IST)
    rows = []
    for i, t in enumerate(ts):
        if i < 12:
            o, h, l, c = (
                base - 20.0,
                base + 20.0 if i == 5 else base,
                base - 50.0 if i == 2 else base - 35.0,
                base - 10.0,
            )
        elif i < len(ts) - 1:
            b = base + 30.0 + (i - 12) * 3.0
            o, h, l, c = b, b + 6.0, b - 4.0, b + 4.0
        else:
            o, h, l, c = base + 80.0, base + 105.0, base + 40.0, base + 100.0
        rows.append(
            {"timestamp": t, "open": o, "high": h, "low": l, "close": c, "volume": 15_000.0}
        )
    return pd.DataFrame(rows)


def test_s2_trading_dte_parity_across_weekends():
    from engine.detectors.initial_balance import detect_initial_balance_setups

    reset_gg4_trace_cache()
    cases = [
        # (sym, ref_day, prior_day, expiry_day, expected_trading_dte, should_trigger)
        ("NIFTY", "2026-12-10", "2026-12-09", "2026-12-15", 3, True),  # Thu -> Tue = 3 trading DTE
        ("NIFTY", "2026-12-09", "2026-12-08", "2026-12-15", 4, True),  # Wed -> Tue = 4 trading DTE
        ("SENSEX", "2026-12-11", "2026-12-10", "2026-12-17", 4, True),  # Fri -> Thu = 4 trading DTE
        (
            "NIFTY",
            "2026-12-14",
            "2026-12-11",
            "2026-12-15",
            1,
            False,
        ),  # Mon -> Tue = 1 trading DTE (excluded)
    ]
    for sym, ref_day, prior_day, exp_day, exp_tdte, should_trigger in cases:
        base = 84000.0 if sym == "SENSEX" else 25900.0
        step = 100.0 if sym == "SENSEX" else 50.0
        spot = base + 100.0
        df_5m = _make_s2_ib_pullback_df(ref_day, base=base)
        df_daily = _make_daily_prior(prior_day, close_px=base - 40.0)
        chain = _make_chain(sym=sym, spot=spot, expiry=exp_day, iv=24.0, step=step)
        y, m, d = (int(x) for x in ref_day.split("-"))
        alerts = detect_initial_balance_setups(
            symbol=sym,
            spot=spot,
            df_5m=df_5m,
            chain=chain,
            ref_time=datetime(y, m, d, 12, 35, tzinfo=IST),
            df_daily=df_daily,
        )
        s2 = [a for a in alerts if (a.metrics or {}).get("golden_goose_sleeve") == "S2_PM_PB_CR"]
        if should_trigger:
            assert len(s2) == 1, (
                f"Expected S2 trigger for {sym} {ref_day}->{exp_day} (tdte={exp_tdte})"
            )
            assert s2[0].metrics["dte"] == exp_tdte
        else:
            assert s2 == [], (
                f"Expected S2 exclusion for {sym} {ref_day}->{exp_day} (tdte={exp_tdte})"
            )


def test_gg4_decision_trace_emits_structured_and_throttled(tmp_path, monkeypatch):
    from engine.detection_context import DetectionContext
    from engine.detectors.afternoon_thrust import detect_afternoon_thrust
    from engine.detectors.defined_risk_neutral import detect_defined_risk_neutral
    from engine.detectors.initial_balance import detect_initial_balance_setups

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "trace_data"))
    reset_gg4_trace_cache()
    clear_telemetry()
    with shadow_candidate_evaluator._lock:
        shadow_candidate_evaluator._candidates.clear()
        shadow_candidate_evaluator._seen_episodes.clear()

    # 1. S3/S4 trace on Sensex 0DTE with VRP <= 0 inside 10:15-10:35 IST
    ts_s3 = pd.date_range("2026-12-10 09:15", "2026-12-10 10:25", freq="5min", tz=IST)
    df_s3 = pd.DataFrame(
        {"open": 84600.0, "high": 84620.0, "low": 84580.0, "close": 84605.0, "volume": 10_000.0},
        index=ts_s3,
    )
    ctx_s3 = DetectionContext(
        symbol="BFO:SENSEX",
        canonical_symbol="SENSEX",
        exchange="BFO",
        segment="FNO_INDEX",
        ltp=84605.0,
        prev_close=84600.0,
        candles_5m=df_s3,
        candles_15m=df_s3,
        candles_daily=_make_daily_prior("2026-12-09", close_px=84600.0),
        option_chain=_make_chain(
            sym="SENSEX", spot=84605.0, expiry="2026-12-10", iv=2.0, step=100.0
        ),
        vix=14.5,
        timestamp=datetime(2026, 12, 10, 10, 20, tzinfo=IST),
    )
    assert detect_defined_risk_neutral(ctx_s3, ref_time=ctx_s3.timestamp) is None
    # Duplicate in same 15m slot is throttled
    assert (
        detect_defined_risk_neutral(ctx_s3, ref_time=datetime(2026, 12, 10, 10, 22, tzinfo=IST))
        is None
    )

    # 2. S2 trace on NIFTY with 1 trading DTE
    df_s2 = _make_s2_ib_pullback_df("2026-12-14", base=25900.0)
    detect_initial_balance_setups(
        symbol="NIFTY",
        spot=26000.0,
        df_5m=df_s2,
        chain=_make_chain(sym="NIFTY", spot=26000.0, expiry="2026-12-15", iv=24.0),
        ref_time=datetime(2026, 12, 14, 12, 35, tzinfo=IST),
        df_daily=_make_daily_prior("2026-12-11", close_px=25860.0),
    )

    # 3. S1 trace on Sensex 0DTE with no morning breakout
    df_s1 = _make_s1_df("2026-12-10", bull=False, base=84500.0)
    df_s1.iloc[-1, df_s1.columns.get_loc("close")] = 84490.0
    detect_afternoon_thrust(
        symbol="SENSEX",
        df_5m=df_s1,
        ltp=84490.0,
        vwap=84510.0,
        ref_time=datetime(2026, 12, 10, 13, 30, tzinfo=IST),
        ignore_time_gate=False,
    )

    traces = [e for e in get_recent_events(limit=50) if e.get("event_type") == "GG4_DECISION_TRACE"]
    sleeves_traced = {t["details"]["sleeve"] for t in traces}
    assert {"S3_0DTE_GEX_FLY", "S2_PM_PB_CR", "S1_0DTE_BO_EMA"} <= sleeves_traced
    # Throttled: exactly 1 S3 trace in the 10:15 slot
    assert sum(1 for t in traces if t["details"]["sleeve"] == "S3_0DTE_GEX_FLY") == 1
    for t in traces:
        assert {"sleeve", "underlying", "dte_trading", "vrp", "net_gex", "skip_reason"} <= set(
            t["details"].keys()
        )
    sc_gates = [c.suppressed_by_gate for c in shadow_candidate_evaluator._candidates]
    assert "GG4_DECISION_TRACE:S3_0DTE_GEX_FLY" in sc_gates
    assert "GG4_DECISION_TRACE:S2_PM_PB_CR" in sc_gates
    assert "GG4_DECISION_TRACE:S1_0DTE_BO_EMA" in sc_gates


def test_paper_shadow_executor_unconditionally_blocks_biocon_and_non_gg4(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "pse_strict"))
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    monkeypatch.setenv("AUTO_PAPER_SHADOW_EXECUTE", "1")
    # Even if legacy bypass env var is set, allowlist MUST hold unconditionally
    monkeypatch.setenv("PAPER_SHADOW_ALLOW_NON_GG4", "1")
    ol.close_orders_db()
    cw_mod._DEFAULT_WATCHDOG = None
    exe = pse_mod.PaperShadowExecutor(state_path=tmp_path / "pse_strict_state.json")
    try:
        biocon_alert = SimpleNamespace(
            alert_id="aa-order-flow-divergence-biocon-bear-exhaust-20261210",
            symbol="BIOCON",
            exchange="NSE",
            alert_type="ORDER_FLOW_DIVERGENCE",
            stage="IGNITED",
            direction="BEARISH",
            environment="LIVE",
            is_live=True,
            is_invalidated=False,
            is_expired=False,
            confidence=85,
            ltp=406.5,
            trigger_level=406.5,
            stop_loss=410.11,
            target_level=399.28,
            lot_size=1,
            metrics={"conviction_tier": "APEX_CONFLUENCE"},
            actionable_plan={},
        )
        opt_mom_alert = SimpleNamespace(
            alert_id="aa-options-momentum-bse-pe-4050-0915-20261210",
            symbol="NSE:BSE26DEC4050PE",
            contract_symbol="NSE:BSE26DEC4050PE",
            exchange="NFO",
            alert_type="OPTIONS_MOMENTUM",
            stage="IGNITED",
            direction="BEARISH",
            environment="LIVE",
            is_live=True,
            is_invalidated=False,
            is_expired=False,
            confidence=96,
            ltp=132.4,
            option_premium=132.4,
            stop_loss=123.9,
            target_level=178.0,
            lot_size=375,
            metrics={"conviction_tier": "APEX_CONFLUENCE"},
            actionable_plan={},
        )
        non_gg4_spread = SimpleNamespace(
            alert_id="aa-non-gg4-spread-20261210",
            symbol="RELIANCE",
            exchange="NFO",
            alert_type="INDEX_POSITIONAL_SPREAD",
            stage="IGNITED",
            direction="BULLISH",
            environment="LIVE",
            is_live=True,
            is_invalidated=False,
            is_expired=False,
            confidence=85,
            ltp=100.0,
            lot_size=250,
            metrics={
                "hedged_spread": {
                    "strategy_name": "CUSTOM_SPREAD",
                    "legs": [
                        {"symbol": "NFO:RELIANCE26DEC1300CE", "side": "BUY", "quantity": 250},
                        {"symbol": "NFO:RELIANCE26DEC1340CE", "side": "SELL", "quantity": 250},
                    ],
                }
            },
            actionable_plan={},
        )
        for bad in (biocon_alert, opt_mom_alert, non_gg4_spread):
            assert exe._is_eligible_alert(bad) is False
            assert exe.maybe_execute_entry(bad) is None
        # Direct multi-leg internal call also rejects non-allowlisted sleeve
        assert (
            exe._maybe_execute_spread_entry(
                alert=non_gg4_spread,
                aid=non_gg4_spread.alert_id,
                spread_d=non_gg4_spread.metrics["hedged_spread"],
                plan={},
                metrics=non_gg4_spread.metrics,
                quotes_map={},
            )
            is None
        )
        assert summarize_execution_tco(mode="PAPER")["trade_count"] == 0
        rep = cw_mod.get_cusum_watchdog().get_status_report()
        assert rep["streams_monitored"] == 0
        assert not any(s["detector"] in ("BIOCON", "NON_GG4_STOCK") for s in rep["streams"])
    finally:
        ol.close_orders_db()
        cw_mod._DEFAULT_WATCHDOG = None


def test_s4_0dte_condor_steps_inward_when_006d_wings_illiquid_lt_4():
    from engine.detection_context import DetectionContext
    from engine.detectors.defined_risk_neutral import detect_defined_risk_neutral

    reset_gg4_trace_cache()
    ts = pd.date_range("2026-12-15 09:15", "2026-12-15 10:25", freq="5min", tz=IST)
    df_5m = pd.DataFrame(
        {"open": 25940.0, "high": 26055.0, "low": 25810.0, "close": 25945.0, "volume": 100_000.0},
        index=ts,
    )
    daily_idx = pd.date_range("2026-11-10", "2026-12-14", freq="B", tz=IST)
    closes_d = [25900.0 + ((-1) ** i) * 35.0 for i in range(len(daily_idx))]
    df_daily = pd.DataFrame(
        {
            "open": closes_d,
            "high": [c + 60.0 for c in closes_d],
            "low": [c - 60.0 for c in closes_d],
            "close": closes_d,
            "volume": 1_000_000.0,
        },
        index=daily_idx,
    )

    # 0.06d wings (25750 PE / 26150 CE) are < Rs 4.0; 0.09d wings (25800 PE / 26100 CE) are >= Rs 4.0
    chain = [
        SimpleNamespace(
            symbol="NFO:NIFTY26D1525750PE",
            underlying="NIFTY",
            strike=25750.0,
            expiry="2026-12-15",
            option_type="PE",
            last_price=1.5,
            best_bid=1.45,
            best_ask=1.55,
            delta=-0.06,
            gamma=0.0001,
            oi=500_000,
            iv=22.0,
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D1525800PE",
            underlying="NIFTY",
            strike=25800.0,
            expiry="2026-12-15",
            option_type="PE",
            last_price=5.5,
            best_bid=5.4,
            best_ask=5.6,
            delta=-0.09,
            gamma=0.0002,
            oi=700_000,
            iv=22.0,
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D1525850PE",
            underlying="NIFTY",
            strike=25850.0,
            expiry="2026-12-15",
            option_type="PE",
            last_price=28.0,
            best_bid=27.8,
            best_ask=28.2,
            delta=-0.20,
            gamma=0.0004,
            oi=900_000,
            iv=22.0,
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D1526050CE",
            underlying="NIFTY",
            strike=26050.0,
            expiry="2026-12-15",
            option_type="CE",
            last_price=29.0,
            best_bid=28.8,
            best_ask=29.2,
            delta=0.20,
            gamma=0.0004,
            oi=950_000,
            iv=22.0,
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D1526100CE",
            underlying="NIFTY",
            strike=26100.0,
            expiry="2026-12-15",
            option_type="CE",
            last_price=5.8,
            best_bid=5.7,
            best_ask=5.9,
            delta=0.09,
            gamma=0.0002,
            oi=650_000,
            iv=22.0,
        ),
        SimpleNamespace(
            symbol="NFO:NIFTY26D1526150CE",
            underlying="NIFTY",
            strike=26150.0,
            expiry="2026-12-15",
            option_type="CE",
            last_price=1.4,
            best_bid=1.35,
            best_ask=1.45,
            delta=0.06,
            gamma=0.0001,
            oi=450_000,
            iv=22.0,
        ),
    ]
    ctx = DetectionContext(
        symbol="NFO:NIFTY",
        canonical_symbol="NIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        ltp=25945.0,
        prev_close=25962.0,
        candles_5m=df_5m,
        candles_15m=df_5m,
        candles_daily=df_daily,
        option_chain=chain,
        vix=14.0,
        timestamp=datetime(2026, 12, 15, 10, 27, tzinfo=IST),
    )
    alert = detect_defined_risk_neutral(ctx, ref_time=ctx.timestamp, trinity_only=True)
    assert alert is not None
    assert alert.metrics["golden_goose_sleeve"] == "S4_0DTE_CONDOR_COMB"
    assert alert.metrics["hedged_spread"]["wing_delta"] == 0.09
    assert alert.metrics["hedged_spread"]["buy_wings_l2_clean"] is True
    assert all(leg["premium"] >= 4.0 for leg in alert.metrics["hedged_spread"]["legs"])

    # Outside 10:15-10:35 window, trinity_only=True must suppress legacy non-GG4 condors
    assert (
        detect_defined_risk_neutral(
            ctx, ref_time=datetime(2026, 12, 15, 11, 0, tzinfo=IST), trinity_only=True
        )
        is None
    )


def test_get_ohlc_never_sprays_bse_prefix_for_nse_derivative():
    import market.quotes as mq

    seen_batches = []

    def _fake_get_quote(instruments, **kwargs):
        seen_batches.append(list(instruments))
        return {
            instruments[0]: mq.Quote(
                symbol=instruments[0],
                last_price=134.5,
                open=130.0,
                high=136.0,
                low=129.0,
                close=131.0,
                volume=1000,
            )
        }

    with patch("market.quotes.get_quote", side_effect=_fake_get_quote):
        res = mq.get_ohlc("NSE:HEROMOTOCO26DEC5300CE")
    assert res["last_price"] == 134.5
    assert seen_batches
    assert not any(s.startswith(("BSE:", "BFO:", "MCX:")) for batch in seen_batches for s in batch)


def test_warm_index_cycle_context_respects_wall_budget():
    import time as _t
    from engine.pipeline.universe_scheduler import warm_index_cycle_context

    def _slow_ohlcv(sym, **kwargs):
        _t.sleep(1.2)
        return None

    chains_map = {}
    ohlcv_map = {}
    t0 = _t.monotonic()
    warm_index_cycle_context(
        ["NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX"],
        chains_map=chains_map,
        ohlcv_map=ohlcv_map,
        resolve_exchange_fn=lambda s: "BSE" if s == "SENSEX" else "NSE",
        get_index_ohlcv_fn=_slow_ohlcv,
        wall_budget_sec=0.5,
    )
    elapsed = _t.monotonic() - t0
    assert elapsed < 1.5
