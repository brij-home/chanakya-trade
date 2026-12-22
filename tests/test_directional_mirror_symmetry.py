"""Automated Bull / Bear antisymmetry & Neutral isolation fuzz suite.

Guarantees directional parity by construction across core deterministic gates,
regime checks, screener alignment, scrutiny fallbacks, and the purged meta-labeler.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from engine.detectors.index_directional_gates import get_cached_screener_alignment
from engine.market_regime_gate import evaluate_index_tide_gate
from engine.pipeline.scrutiny_fallbacks import generate_quantitative_fallback
from engine.pipeline.scrutiny_validators import validate_sector_rrg_alignment_gate
from engine.research.udiff_ablation import (
    compute_option_roundtrip_cost_pct,
    evaluate_purged_meta_labeler,
)


@pytest.mark.parametrize("mag", [0.25, 0.40, 0.75, 1.50])
def test_index_tide_gate_exact_mirror_symmetry(mag: float) -> None:
    """Bullish tide (+mag above VWAP) blocks BEARISH identically to bearish tide (-mag below VWAP) blocking BULLISH."""
    spot = 24500.0
    bull_q = SimpleNamespace(last_price=spot * 1.004, vwap=spot, change_pct=mag)
    bear_q = SimpleNamespace(last_price=spot * 0.996, vwap=spot, change_pct=-mag)

    res_bear_vs_bull = evaluate_index_tide_gate(
        "RELIANCE", "BEARISH", rvol=1.0, quotes_map={"NIFTY": bull_q}
    )
    res_bull_vs_bear = evaluate_index_tide_gate(
        "RELIANCE", "BULLISH", rvol=1.0, quotes_map={"NIFTY": bear_q}
    )
    assert res_bear_vs_bull.is_vetoed == res_bull_vs_bear.is_vetoed is True

    # Neutral direction is never falsely vetoed by directional tide
    res_neutral = evaluate_index_tide_gate(
        "RELIANCE", "NEUTRAL", rvol=1.0, quotes_map={"NIFTY": bull_q}
    )
    assert res_neutral.is_vetoed is False


@pytest.mark.parametrize("rs_mag", [1.0, 1.6, 2.5])
def test_gate23_sector_rrg_decoupling_exact_mirror(rs_mag: float) -> None:
    """+rs_mag decouples Call from LAGGING sector identically to -rs_mag decoupling Put from LEADING sector."""
    tw_lag = MagicMock(
        status="OK",
        quadrant="LAGGING",
        rs_momentum=96.0,
        intraday_alignment="INTRADAY_BEARISH_DIVERGENCE",
        intraday_rs=-1.5,
        sector="IT",
        rs_ratio=97.0,
    )
    tw_lead = MagicMock(
        status="OK",
        quadrant="LEADING",
        rs_momentum=104.0,
        intraday_alignment="INTRADAY_BULLISH_DIVERGENCE",
        intraday_rs=1.5,
        sector="IT",
        rs_ratio=103.0,
    )
    call_alert = MagicMock(option_type="CE", segment="FNO_STOCK")
    put_alert = MagicMock(option_type="PE", segment="FNO_STOCK")

    with patch("analysis.sector_rotation.get_stock_tailwind", return_value=tw_lag):
        ok_ce, _, _ = validate_sector_rrg_alignment_gate(
            alert=call_alert,
            clean_sym="INFY",
            sym="INFY",
            direction="BULLISH",
            metrics_dict={"sector_rs": rs_mag},
            is_non_equity_desk=False,
            is_index_sym=False,
            flags={},
        )
    with patch("analysis.sector_rotation.get_stock_tailwind", return_value=tw_lead):
        ok_pe, _, _ = validate_sector_rrg_alignment_gate(
            alert=put_alert,
            clean_sym="INFY",
            sym="INFY",
            direction="BEARISH",
            metrics_dict={"sector_rs": -rs_mag},
            is_non_equity_desk=False,
            is_index_sym=False,
            flags={},
        )
    assert ok_ce == ok_pe


@pytest.mark.parametrize(
    "fut_pair,opt_pair",
    [
        (("LONG_BUILDUP", "SHORT_BUILDUP"), ("CALL_LONG_BUILDUP", "PUT_LONG_BUILDUP")),
        (("SHORT_COVERING", "LONG_UNWINDING"), ("PUT_WRITING_FLOOR", "CALL_WRITING_WALL")),
    ],
)
def test_screener_alignment_mirror_and_neutral_zero(
    fut_pair: tuple[str, str], opt_pair: tuple[str, str]
) -> None:
    bull_ctx = {
        "provenance": "REAL/LIVE",
        "fut_oi_bias": fut_pair[0],
        "opt_flow_bias": opt_pair[0],
        "hot_contracts": [],
        "matched_screens": [],
    }
    bear_ctx = {
        "provenance": "REAL/LIVE",
        "fut_oi_bias": fut_pair[1],
        "opt_flow_bias": opt_pair[1],
        "hot_contracts": [],
        "matched_screens": [],
    }
    with patch(
        "market.fyers_screener_funnel.get_cached_screener_symbol_context",
        return_value=bull_ctx,
    ):
        d_bull = get_cached_screener_alignment(clean_sym="NIFTY", direction="BULLISH")["conf_delta"]
        d_neut = get_cached_screener_alignment(clean_sym="NIFTY", direction="NEUTRAL")["conf_delta"]
    with patch(
        "market.fyers_screener_funnel.get_cached_screener_symbol_context",
        return_value=bear_ctx,
    ):
        d_bear = get_cached_screener_alignment(clean_sym="NIFTY", direction="BEARISH")["conf_delta"]

    assert d_bull == d_bear > 0
    assert d_neut == 0


def test_neutral_scrutiny_fallback_never_triggers_directional_veto() -> None:
    class _Res:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    for nifty_chg in (-1.5, 0.0, 1.5):
        alert = SimpleNamespace(
            alert_type="DEFINED_RISK_NEUTRAL",
            symbol="NIFTY",
            direction="NEUTRAL",
            exchange="NFO",
            segment="FNO_INDEX",
            option_type="",
            contract_symbol="",
            ltp=24500.0,
            stop_loss=30.0,
            target_level=15.0,
            headline="Iron Condor",
            summary="Neutral corridor",
            actionable_plan={
                "action": "EXECUTE_IRON_CONDOR",
                "preferred_vehicle": "DEFINED_RISK_SPREAD",
            },
            metrics={"nifty_change_pct": nifty_chg},
        )
        res = generate_quantitative_fallback(
            alert, {"nifty_change_pct": nifty_chg}, result_cls=_Res
        )
        assert res.status == "QUANT_VERIFIED"


def test_purged_meta_labeler_refuses_small_or_one_sided_samples() -> None:
    rep_small = evaluate_purged_meta_labeler([[1.0, 2.0]] * 20, [0.01] * 20)
    assert rep_small.status == "UNAVAILABLE"

    rep_one_sided = evaluate_purged_meta_labeler(
        [[float(i), 1.0] for i in range(250)], [0.02] * 250
    )
    assert rep_one_sided.status == "UNCALIBRATED_ONE_SIDED"
    assert rep_one_sided.brier_score is None


def test_option_roundtrip_cost_reflects_apr2026_stt_and_prime() -> None:
    from datetime import date

    pre_apr = compute_option_roundtrip_cost_pct(
        100.0, 120.0, 65, exchange="NSE", broker_plan="PRIME", trade_date=date(2026, 3, 25)
    )
    post_apr = compute_option_roundtrip_cost_pct(
        100.0, 120.0, 65, exchange="NSE", broker_plan="PRIME", trade_date=date(2026, 12, 22)
    )
    assert post_apr > pre_apr > 0.0


def test_udiff_bfo_expiry_close_uses_intrinsic_and_share_volume(tmp_path) -> None:
    from datetime import date

    import polars as pl

    from data.exchange_udiff_sync import parse_udiff_fo_bhavcopy
    from engine.research.udiff_ablation import compute_lot_adjusted_option_liquidity

    csv_bytes = (
        "TradDt,TckrSymb,XpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,SttlmPric,TtlTradgVol,OpnIntrst\n"
        "2026-12-03,SENSEX,2026-12-03,83000,PE,SENSEX26D0383000PE,91.55,168.95,0.05,83367.37,83367.37,648684660,3049740\n"
        "2026-12-03,SENSEX,2026-12-03,83200,CE,SENSEX26D0383200CE,210.0,320.0,5.0,83367.37,83367.37,100000,50000\n"
    ).encode("utf-8")
    df = parse_udiff_fo_bhavcopy(
        csv_bytes, trade_date=date(2026, 12, 3), exchange="BFO", filename_hint="bfo.csv"
    )
    pe = df[df["option_type"] == "PE"].iloc[0]
    ce = df[df["option_type"] == "CE"].iloc[0]
    assert pe["close"] == 0.0
    assert pe["expiry_settlement_price"] == 83367.37
    assert abs(ce["close"] - 167.37) < 0.01

    # Hermetic DuckDB test simulating a legacy unpatched BFO expiry Parquet file
    part_dir = tmp_path / "udiff_fo" / "exchange=BFO" / "instrument=OPT" / "year=2026" / "month=12"
    part_dir.mkdir(parents=True)
    pl.DataFrame(
        [
            {
                "ts": "2026-12-03",
                "underlying": "SENSEX",
                "expiry_date": "2026-12-03",
                "strike": 83200.0,
                "option_type": "CE",
                "high": 320.0,
                "close": 83367.37,
                "volume": 1_000_000.0,
                "oi": 500_000.0,
            }
        ]
    ).write_parquet(part_dir / "part.parquet")
    res = compute_lot_adjusted_option_liquidity(lake_root=tmp_path, exchange="BFO", top_n=3)
    assert res["status"] == "OK"
    assert res["unit_contract"] == "bfo_vol_shares_and_expiry_intrinsic"
    # 1,000,000 shares * intrinsic 167.37 = Rs 16.737 Cr (0.000167 Lakh Cr), NOT Rs 8,337 Cr
    assert 16.0 < res["segments"][0]["median_turnover_cr"] < 17.5


def test_symbol_master_parquet_fast_path_matches_json(tmp_path) -> None:
    import json
    import polars as pl
    from market.symbol_master import _read_master_cache

    src = tmp_path / "DEMO_CM.json"
    pq_dir = tmp_path / "parquet"
    pq_dir.mkdir()
    sample = {
        "NSE:ABC-EQ": {"fyToken": "101", "exToken": 1, "minLotSize": 1},
        "NSE:XYZ-EQ": {"fyToken": "102", "exToken": 2, "minLotSize": 1},
    }
    src.write_text(json.dumps(sample), encoding="utf-8")
    rows = [{"symbol": k, **v} for k, v in sample.items()]
    pl.DataFrame(rows).write_parquet(pq_dir / "DEMO_CM.parquet")
    loaded = _read_master_cache(src)
    assert loaded == sample
