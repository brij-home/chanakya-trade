"""Phase C verification tests: accelerated event-bus replay, mode='REPLAY' TCO isolation, purged OOS calibration, and selective feature flags."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from alpha.live_bridge import (
    is_alpha_sleeve_flag_enabled,
    is_alpha_sleeve_qualified,
)
from alpha.meta_model import (
    LGBMPurgedMetaArtifact,
    load_persisted_meta_artifact,
    save_calibration_artifact,
)
from engine.graduation_gate import evaluate_live_graduation_scorecard
import engine.order_lifecycle as ol
from market.event_bus import BarEvent, OptionChainEvent, get_market_event_bus
from research.accelerated_replay import (
    ReplayConfig,
    _compute_sleeve_metrics,
    format_calibration_markdown_report,
    run_accelerated_replay,
    ReplayTradeRecord,
)
from storage.market_lake import DuckDBMarketLake
from storage.state_db import summarize_execution_tco


def _seed_64_expiries_lake(base_dir: Path) -> DuckDBMarketLake:
    """Seed DuckDBMarketLake with 32 NFO Tuesday + 32 BFO Thursday expiries & EOD series."""
    lake = DuckDBMarketLake(base_dir=base_dir)
    # 250 business days up to 2026-12-04
    dates = pd.bdate_range("2025-12-01", "2026-12-04")
    rng = np.random.default_rng(7)
    n_days = len(dates)

    # Low-vol mean-reverting series around 25000 (NIFTY) & 82000 (SENSEX)
    nifty_px = 25000.0 + np.cumsum(rng.normal(0.0, 45.0, n_days))
    sensex_px = 82000.0 + np.cumsum(rng.normal(0.0, 140.0, n_days))
    for sym, exch, px in [("NIFTY", "NSE", nifty_px), ("SENSEX", "BSE", sensex_px)]:
        df_s = pd.DataFrame(
            {
                "ts": dates,
                "open": px - 15.0,
                "high": px + 35.0,
                "low": px - 35.0,
                "close": px,
                "volume": 250000.0,
            }
        )
        lake.upsert_bars(df_s, symbol=sym, exchange=exch, instrument="INDEX", interval="day")

    # Seed correlated + cointegrated constituents & pairs (HDFCBANK/ICICIBANK, TCS/INFY, RELIANCE, AXISBANK)
    base_mkt = np.cumsum(rng.normal(0.0, 6.0, n_days))
    for i, sym in enumerate(
        ["HDFCBANK", "ICICIBANK", "TCS", "INFY", "RELIANCE", "AXISBANK", "SBIN"]
    ):
        noise = rng.normal(0.0, 4.0, n_days)
        c_px = 1200.0 + i * 150.0 + base_mkt * 0.5 + noise
        lake.upsert_bars(
            pd.DataFrame(
                {
                    "ts": dates,
                    "open": c_px - 4.0,
                    "high": c_px + 8.0,
                    "low": c_px - 8.0,
                    "close": c_px,
                    "volume": 100000.0,
                }
            ),
            symbol=sym,
            exchange="NSE",
            instrument="EQ",
            interval="day",
        )

    # Pick 32 Tuesdays (weekday==1) for NIFTY & 32 Thursdays (weekday==3) for SENSEX after warmup
    tuesdays = [d.date() for d in dates[45:] if d.weekday() == 1][:32]
    thursdays = [d.date() for d in dates[45:] if d.weekday() == 3][:32]

    all_exps = [("NIFTY", "NFO", d, 100.0) for d in tuesdays] + [
        ("SENSEX", "BFO", d, 200.0) for d in thursdays
    ]
    for und, exch, exp_d, step in all_exps:
        spot_series = nifty_px if und == "NIFTY" else sensex_px
        idx_pos = int(np.searchsorted(dates.date, exp_d))
        spot_val = float(spot_series[min(idx_pos, len(spot_series) - 1)])
        atm = round(spot_val / step) * step
        t_entry = datetime.combine(exp_d - timedelta(days=1), datetime.min.time()).replace(
            hour=9, minute=30
        )
        t_exit = datetime.combine(exp_d, datetime.min.time()).replace(hour=15, minute=25)
        for k_offset in (-2, -1, 0, 1, 2):
            strike = atm + k_offset * step
            for opt_tp in ("CE", "PE"):
                sym = f"{exch}:{und}{exp_d:%y%m%d}{int(strike)}{opt_tp}"
                # Positive VRP (~22% IV vs ~9% RV): ATM decays toward intrinsic at expiry
                entry_ltp = 190.0 if k_offset == 0 else (95.0 if abs(k_offset) == 1 else 45.0)
                exit_ltp = max(0.5, entry_ltp * (0.45 if k_offset == 0 else 0.25))
                cdf = pd.DataFrame(
                    [
                        {
                            "ts": t_entry,
                            "open": entry_ltp,
                            "high": entry_ltp + 4.0,
                            "low": entry_ltp - 4.0,
                            "close": entry_ltp,
                            "volume": 50000.0,
                            "oi": 400000.0,
                            "iv": 22.0,
                            "delta": 0.50 if k_offset == 0 else 0.25,
                            "official_close": entry_ltp,
                            "expiry_settlement_price": np.nan,
                        },
                        {
                            "ts": t_exit,
                            "open": exit_ltp + 2.0,
                            "high": exit_ltp + 3.0,
                            "low": exit_ltp,
                            "close": exit_ltp,
                            "volume": 80000.0,
                            "oi": 300000.0,
                            "iv": 18.0,
                            "delta": 0.40 if k_offset == 0 else 0.15,
                            "official_close": exit_ltp,
                            "expiry_settlement_price": exit_ltp,
                        },
                    ]
                )
                lake.upsert_expired_fno_history(
                    cdf,
                    symbol=sym,
                    underlying=und,
                    expiry_date=exp_d.isoformat(),
                    strike=strike,
                    option_type=opt_tp,
                    exchange=exch,
                    interval="5m",
                    provider="test_seed",
                )
    return lake


@pytest.mark.slow
def test_accelerated_replay_60_expiries_and_mode_replay_tco_isolation(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "phase_c_data"))
    ol.close_orders_db()
    try:
        lake = _seed_64_expiries_lake(tmp_path / "lake")
        cfg = ReplayConfig(
            underlyings=("NIFTY", "SENSEX"),
            persist_tco_logs=True,
            account_id="REPLAY_TEST",
        )
        res = run_accelerated_replay(lake=lake, config=cfg)

        assert res.expiries_replayed >= 60
        assert res.nse_tuesday_expiries >= 30
        assert res.bse_thursday_expiries >= 30
        assert res.total_trades > 0

        # Offline REPLAY fills recorded in execution_tco_logs with mode='REPLAY'
        replay_tco = summarize_execution_tco(mode="REPLAY", limit=5000)
        assert replay_tco["trade_count"] > 0
        # Live SHADOW/PAPER graduation summary MUST strictly ignore mode='REPLAY' rows
        shadow_tco = summarize_execution_tco(limit=5000)
        assert shadow_tco["trade_count"] == 0

        card = evaluate_live_graduation_scorecard(verify_live_sebi_preflight=False)
        by_id = {c.check_id: c for c in card.checks}
        assert by_id["execution_tco_slippage_parity"].details["trade_count"] == 0
        assert by_id["execution_tco_slippage_parity"].passed is False

        # Report rendering works cleanly
        md = format_calibration_markdown_report(res)
        assert "Alpha Calibration" in md
        assert "mode='REPLAY'" in md
    finally:
        ol.close_orders_db()


def test_purged_oos_artifact_persistence_and_graduation_wiring(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "phase_c_grad"))
    ol.close_orders_db()
    try:
        # Before saving artifact, graduation gate fails closed on alpha_purged_oos_validation
        card_empty = evaluate_live_graduation_scorecard(verify_live_sebi_preflight=False)
        by_empty = {c.check_id: c for c in card_empty.checks}
        assert by_empty["alpha_purged_oos_validation"].passed is False
        assert by_empty["alpha_purged_oos_validation"].details["evaluated"] is False

        art = LGBMPurgedMetaArtifact(
            status="CALIBRATED",
            sample_count=260,
            win_count=165,
            loss_count=95,
            avg_win_r=1.65,
            avg_loss_r=-0.85,
            oos_folds_evaluated=4,
            oos_brier_lgbm=0.172,
            oos_brier_baseline=0.235,
            brier_skill_score_causal=0.26,
            expected_calibration_error=0.025,
            beats_baseline=True,
            profit_factor_after_tco=1.92,
            max_drawdown_pct=3.4,
            sharpe=1.85,
            promoted_sleeves=("VRP",),
            parked_sleeves=("DISPERSION", "PAIRS_KALMAN"),
            trained_at=datetime.now(timezone.utc).isoformat(),
            provenance="TEST_REAL_DUCKDB_CALIBRATION",
        )
        saved_path = save_calibration_artifact(art)
        assert saved_path.exists()

        loaded = load_persisted_meta_artifact()
        assert loaded is not None
        assert loaded.oos_brier_lgbm == pytest.approx(0.172)
        assert loaded.profit_factor_after_tco == pytest.approx(1.92)
        assert loaded.promoted_sleeves == ("VRP",)

        card_eval = evaluate_live_graduation_scorecard(verify_live_sebi_preflight=False)
        by_eval = {c.check_id: c for c in card_eval.checks}
        alpha_check = by_eval["alpha_purged_oos_validation"]
        assert alpha_check.passed is True
        assert alpha_check.details["evaluated"] is True
        assert alpha_check.details["brier_score"] == pytest.approx(0.172)
        assert alpha_check.details["baseline_brier"] == pytest.approx(0.235)
        assert alpha_check.details["sample_count"] == 260
        assert alpha_check.details["fold_count"] == 4
        assert alpha_check.details["profit_factor_after_tco"] == pytest.approx(1.92)
    finally:
        ol.close_orders_db()


def test_selective_promotion_gate_feature_flags_and_auto_alert_bridge(tmp_path: Path, monkeypatch):
    from engine.auto_alert_engine import AutoAlertEngine

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "phase_c_bridge"))
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")
    monkeypatch.delenv("ALPHA_SLEEVE_VRP_ENABLED", raising=False)
    monkeypatch.delenv("ALPHA_SLEEVE_DISPERSION_ENABLED", raising=False)

    # 1. Sleeve with PF < 1.35 MUST be parked
    losing_trades = [
        ReplayTradeRecord(
            trade_id=f"T-{i}",
            sleeve="DISPERSION",
            underlying="NIFTY",
            exchange="NFO",
            expiry_date=f"2026-0{(i % 9) + 1}-10",
            trigger_time=f"2026-01-{(i % 20) + 1:02d}T10:00:00+05:30",
            exit_time=f"2026-01-{(i % 20) + 1:02d}T15:25:00+05:30",
            structure="SHORT_INDEX_DISPERSION",
            regime="BALANCED_CHOP",
            quantity=75,
            entry_price=120.0,
            exit_price=110.0,
            gross_pnl_inr=400.0 if i % 3 == 0 else -500.0,
            slippage_inr=30.0,
            charges_inr=90.0,
            net_pnl_inr=280.0 if i % 3 == 0 else -620.0,
            risk_inr=1000.0,
            net_r=0.28 if i % 3 == 0 else -0.62,
        )
        for i in range(18)
    ]
    m_disp = _compute_sleeve_metrics("DISPERSION", losing_trades, config=ReplayConfig())
    assert m_disp.status == "PARKED_UNQUALIFIED"
    assert m_disp.profit_factor_after_tco < 1.35

    # 2. Default feature flags MUST be False
    assert is_alpha_sleeve_flag_enabled("VRP") is False
    assert is_alpha_sleeve_flag_enabled("DISPERSION") is False

    art = LGBMPurgedMetaArtifact(
        status="CALIBRATED",
        sample_count=50,
        win_count=34,
        loss_count=16,
        avg_win_r=1.8,
        avg_loss_r=-0.8,
        oos_folds_evaluated=4,
        oos_brier_lgbm=0.16,
        oos_brier_baseline=0.24,
        beats_baseline=True,
        promoted_sleeves=("VRP",),
        parked_sleeves=("DISPERSION", "PAIRS_KALMAN"),
    )
    save_calibration_artifact(art)

    # 3. Parked sleeve remains blocked EVEN IF its env flag is set to true
    monkeypatch.setenv("ALPHA_SLEEVE_DISPERSION_ENABLED", "true")
    ok_disp, _ = is_alpha_sleeve_qualified("DISPERSION", artifact=art)
    assert ok_disp is False

    # 4. Promoted VRP sleeve stays disabled until flag is explicitly enabled
    ok_vrp_off, _ = is_alpha_sleeve_qualified("VRP", artifact=art)
    assert ok_vrp_off is False

    monkeypatch.setenv("ALPHA_SLEEVE_VRP_ENABLED", "true")
    ok_vrp_on, reason = is_alpha_sleeve_qualified("VRP", artifact=art)
    assert ok_vrp_on is True
    assert "SHADOW" in reason

    # Blocked in EXECUTE unless Phase D burn-in flag set
    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    ok_exec_blk, _ = is_alpha_sleeve_qualified("VRP", artifact=art)
    assert ok_exec_blk is False
    monkeypatch.setenv("TRADING_MODE", "SIMULATE")

    # 5. Wire MarketEventBus -> AutoAlertEngine.scan_alpha_sleeves end-to-end
    monkeypatch.setattr("engine.auto_alert_engine.AutoAlertEngine._load", lambda self: None)
    monkeypatch.setattr(
        "engine.auto_alert_engine.AutoAlertEngine.record_alert", lambda self, a: True
    )
    engine = AutoAlertEngine()
    consumer = engine._get_alpha_bus_consumer()
    bus = get_market_event_bus()
    try:
        base_dt = datetime(2026, 11, 1, 9, 30)
        for day_i in range(50):
            ts_i = base_dt + timedelta(days=day_i)
            # Flat tight price oscillation (~5% RV) while chain ATM IV = 24% -> high positive VRP
            px = 25000.0 + ((-1) ** day_i) * 15.0
            bus.publish_nowait(
                BarEvent(
                    symbol="NIFTY",
                    exchange="NSE",
                    interval="day",
                    ts=ts_i,
                    open=px - 5.0,
                    high=px + 10.0,
                    low=px - 10.0,
                    close=px,
                    volume=100000.0,
                )
            )
        bus.publish_nowait(
            OptionChainEvent(
                underlying="NIFTY",
                expiry_date="2026-12-24",
                spot_price=25000.0,
                ts=datetime(2026, 12, 20, 10, 0),
                contracts=({"strike": 25000.0, "option_type": "CE", "iv": 24.0},),
            )
        )
        bus.drain_once()

        alerts = engine.scan_alpha_sleeves(artifact=art, as_of=datetime(2026, 12, 20, 10, 5))
        assert len(alerts) == 1
        assert alerts[0].alert_type == "ALPHA_VRP"
        assert alerts[0].environment == "SHADOW"
        assert alerts[0].metrics["execution_mode_scope"] == "SHADOW_ONLY"
    finally:
        consumer.detach()


def test_train_lgbm_populates_tco_pf_only_when_net_of_cost():
    from alpha.meta_model import train_lgbm_purged_meta_model

    rng = np.random.default_rng(101)
    base_ts = pd.date_range("2026-01-01 10:15", periods=160, freq="1D")
    recs = []
    for i in range(160):
        vrp = float(rng.uniform(0.5, 6.0))
        win = rng.random() < (0.85 if vrp > 2.5 else 0.15)
        recs.append(
            {
                "timestamp": base_ts[i].isoformat(),
                "sleeve": "S3_0DTE_GEX_FLY",
                "features": {"vrp": vrp, "tod_rvol": 1.3},
                "net_r": 1.2 if win else -0.9,
                "net_pnl_inr": 2400.0 if win else -1800.0,
            }
        )
    art_net = train_lgbm_purged_meta_model(
        recs, n_splits=4, purge_bars=2, embargo_bars=2, outcomes_already_net_of_cost=True
    )
    # Honest gate: synthetic single-feature linear signal has Brier beating constant base rate (0.1992 < 0.2386),
    # while pure L2 logistic beats shrunk LGBM (0.1542) -> UNQUALIFIED_NO_EDGE; TCO PF/MDD/Sharpe must still populate iff net-of-cost.
    assert art_net.oos_brier_lgbm < art_net.oos_brier_constant
    assert art_net.profit_factor_after_tco is not None and art_net.profit_factor_after_tco > 1.0
    assert art_net.max_drawdown_pct is not None and art_net.max_drawdown_pct >= 0.0
    assert art_net.sharpe is not None

    art_gross = train_lgbm_purged_meta_model(
        recs, n_splits=4, purge_bars=2, embargo_bars=2, outcomes_already_net_of_cost=False
    )
    assert art_gross.profit_factor_after_tco is None
    assert art_gross.max_drawdown_pct is None
    assert art_gross.sharpe is None


def test_gg4_historical_replay_executes_s3_and_skips_malformed_partition(tmp_path: Path):
    from research.gg4_replay import GG4ReplayConfig, run_gg4_historical_replay

    lake = DuckDBMarketLake(base_dir=tmp_path / "gg4_lake")
    # 25 prior calm daily bars so RV20 is low (~6%) and PDH/PDL wrap 0DTE IB
    d_dates = pd.bdate_range("2025-12-01", "2026-01-05")
    daily_df = pd.DataFrame(
        {
            "ts": d_dates,
            "open": 25000.0,
            "high": 25120.0,
            "low": 24880.0,
            "close": [25000.0 + ((-1) ** i) * 12.0 for i in range(len(d_dates))],
            "volume": 0.0,
        }
    )
    lake.upsert_bars(daily_df, symbol="NIFTY", exchange="NSE", instrument="INDEX", interval="day")

    # Tuesday 2026-01-06 0DTE 5m spot bars staying tight inside [24950, 25050]
    ts_5m = pd.date_range("2026-01-06 09:15", "2026-01-06 15:00", freq="5min")
    spot_df = pd.DataFrame(
        {
            "ts": ts_5m,
            "open": 25000.0,
            "high": 25030.0,
            "low": 24970.0,
            "close": 25000.0,
            "volume": 0.0,
        }
    )
    lake.upsert_bars(spot_df, symbol="NIFTY", exchange="NSE", instrument="INDEX", interval="5m")

    # Real-schema NFO OPT contracts (ATM CE/PE + 0.12d wings losing theta smoothly from 10:15 to 14:55)
    contract_specs = [
        ("NSE:NIFTY2610625000CE", 25000.0, "CE", 0.50, 0.0020, 120.0, 90.0),
        ("NSE:NIFTY2610625000PE", 25000.0, "PE", -0.50, 0.0020, 118.0, 88.0),
        ("NSE:NIFTY2610625200CE", 25200.0, "CE", 0.12, 0.0004, 18.0, 8.0),
        ("NSE:NIFTY2610624800PE", 24800.0, "PE", -0.12, 0.0004, 16.0, 7.0),
    ]
    for sym, strike, otype, dlt, gam, p_in, p_out in contract_specs:
        cdf = pd.DataFrame(
            [
                {
                    "ts": pd.Timestamp("2026-01-06 10:15"),
                    "open": p_in,
                    "high": p_in,
                    "low": p_in,
                    "close": p_in,
                    "volume": 5000.0,
                    "oi": 250000.0 if otype == "CE" else 100000.0,
                    "iv": 16.0,
                    "delta": dlt,
                    "gamma": gam,
                },
                {
                    "ts": pd.Timestamp("2026-01-06 14:55"),
                    "open": p_out,
                    "high": p_out,
                    "low": p_out,
                    "close": p_out,
                    "volume": 5000.0,
                    "oi": 250000.0 if otype == "CE" else 100000.0,
                    "iv": 16.0,
                    "delta": dlt,
                    "gamma": gam,
                },
            ]
        )
        lake.upsert_expired_fno_history(
            cdf,
            symbol=sym,
            underlying="NIFTY",
            expiry_date="2026-01-06",
            strike=strike,
            option_type=otype,
            interval="5m",
            exchange="NFO",
            instrument="OPT",
        )

    # Malformed non-option schema parquet under BFO OPT partition must be skipped gracefully
    bad_dir = (
        tmp_path
        / "gg4_lake"
        / "fno_history"
        / "exchange=BFO"
        / "instrument=OPT"
        / "year=2026"
        / "month=12"
    )
    bad_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {"ts": [pd.Timestamp("2026-12-01 09:15")], "symbol": ["X"], "interval": ["5m"]}
    ).to_parquet(bad_dir / "part-bad.parquet", index=False)

    res = run_gg4_historical_replay(
        lake=lake,
        config=GG4ReplayConfig(underlyings=("NIFTY", "SENSEX"), persist_tco_logs=False),
    )
    assert res.total_trades >= 1
    s3_trades = [t for t in res.trades if t.sleeve == "S3_0DTE_GEX_FLY"]
    assert len(s3_trades) == 1
    assert s3_trades[0].charges_inr > 0.0
    assert s3_trades[0].net_pnl_inr > 0.0
