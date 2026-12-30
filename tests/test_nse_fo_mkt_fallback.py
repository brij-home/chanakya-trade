"""Tests for official NSE fo{DDMMYYYY}.zip fallback and EpisodicMemory cached regime capture."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import pytest

from data.exchange_udiff_sync import ExchangeUDiFFSync
from data.nse_fo_mkt_fallback import parse_nse_fo_mkt_zip
from engine.episodic_memory import EpisodicTradeMemoryStore, TradeEpisode
from engine.unified_regime_state import UnifiedRegimeSnapshot


def _make_fo_zip(dtag: str, *, include_dup_summary: bool = True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if include_dup_summary:
            zf.writestr(f"fo_{dtag}.csv", "Total volume summary\nProduct,No of Contracts\n")
        zf.writestr(
            f"fo_{dtag}.csv",
            "INSTRUMENT,SYMBOL,EXP_DATE,OPEN_PRICE,HI_PRICE,LO_PRICE,CLOSE_PRICE,OPEN_INT*,TRD_VAL,TRD_QTY\n"
            "FUTIDX,NIFTY,25/01/2027,26000.00,26100.00,25900.00,26050.00,100000,1000.00,5000\n",
        )
        zf.writestr(
            f"op{dtag}.csv",
            "INSTRUMENT,SYMBOL,EXP_DATE,STR_PRICE,OPT_TYPE,OPEN_PRICE,HI_PRICE,LO_PRICE,CLOSE_PRICE,OPEN_INT*,TRD_QTY\n"
            "OPTIDX,NIFTY,29/12/2026,26000.00,CE,100.00,150.00,80.00,120.00,200000,15000\n",
        )
    return buf.getvalue()


def test_parse_nse_fo_mkt_zip_picks_full_table_over_duplicate_summary() -> None:
    df = parse_nse_fo_mkt_zip(_make_fo_zip("29122026"), trade_date=date(2026, 12, 29))
    assert len(df) == 2
    assert set(df["instrument"]) == {"FUT", "OPT"}
    fut = df.loc[df["instrument"] == "FUT"].iloc[0]
    opt = df.loc[df["instrument"] == "OPT"].iloc[0]
    assert fut["symbol"] == "NIFTY_20270125_FUT"
    assert fut["close"] == 26050.0
    assert opt["symbol"] == "NIFTY_20261229_26000CE"
    assert opt["close"] == 120.0


def test_parse_nse_fo_mkt_zip_rejects_wrong_date() -> None:
    with pytest.raises(ValueError, match="NSE_FO_MKT_FALLBACK"):
        parse_nse_fo_mkt_zip(_make_fo_zip("28122026"), trade_date=date(2026, 12, 29))


def test_sync_nse_fo_falls_back_with_honest_provider_tag() -> None:
    calls: list[tuple[str, str]] = []

    class _FakeLake:
        def upsert_bars_batch(self, df, **kw):
            calls.append((kw["instrument"], kw["provider"]))
            return len(df)

    def _dl(url: str, _headers, warmup_url=None):
        if "BhavCopy_NSE_FO_0_0_0_20261229_F_0000" in url:
            raise RuntimeError("404 Not Found")
        if "fo29122026.zip" in url:
            return _make_fo_zip("29122026")
        raise AssertionError(f"Unexpected URL: {url}")

    syncer = ExchangeUDiFFSync(lake=_FakeLake(), downloader=_dl)
    syncer._persist_udiff_metadata_parquet = lambda *a, **kw: None  # type: ignore[method-assign]
    res = syncer.sync_nse_fo(date(2026, 12, 29))
    assert res.status == "OK_FALLBACK"
    assert res.rows_written == 2
    assert calls == [("OPT", "nse_fo_mkt_fallback"), ("FUT", "nse_fo_mkt_fallback")]
    assert any("404" in e for e in res.errors)


def test_episodic_memory_captures_cached_unified_regime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = UnifiedRegimeSnapshot(
        symbol="NIFTY",
        state="TREND_EXPANSION",
        raw_candidate="TREND_EXPANSION",
        confirm_streak=2,
        transitioned=False,
        allowed_sleeves=("MOMENTUM",),
        prefer_defined_risk_spread=False,
        allow_counter_trend_fade=False,
        allow_breakout_chase=True,
        reason="test",
    )
    monkeypatch.setattr("analysis.regime_governor._fresh_live_vix", lambda: None)
    monkeypatch.setattr(
        "engine.unified_regime_state.get_cached_unified_regime",
        lambda s: snap if s == "NIFTY" else None,
    )

    from datetime import datetime

    from config.constants import IST

    store = EpisodicTradeMemoryStore(db_path=tmp_path / "ep.db")
    ep = TradeEpisode(
        episode_id="ep-test-1",
        session_date=datetime.now(IST).strftime("%Y-%m-%d"),
        symbol="NIFTY",
        direction="LONG",
        entry_price=26000.0,
        exit_price=26100.0,
        stop_loss=25950.0,
        target_1=26100.0,
        pnl_pts=100.0,
        pnl_pct=0.38,
        r_multiple=2.0,
        mfe_r=2.1,
        mae_r=0.2,
        execution_efficiency=0.95,
        vix_regime="",
        day_archetype="UNAVAILABLE",
        vpin_regime="",
        holding_duration_mins=30,
        exit_reason="TARGET_1",
        win_loss="WIN",
        narrative="test",
        provenance="RECONCILED_LIVE",
    )
    assert store.record_episode(ep) is True
    conn = store._connect()
    try:
        row = conn.execute(
            "SELECT vix_regime, day_archetype FROM trade_episodes WHERE episode_id='ep-test-1'"
        ).fetchone()
        assert row["day_archetype"] == "TREND_EXPANSION"
        # Must remain UNAVAILABLE (never fake NORMAL_IV) when no live VIX regime provided
        assert row["vix_regime"] == "UNAVAILABLE"
    finally:
        conn.close()
