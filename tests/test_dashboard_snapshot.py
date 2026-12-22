import pytest
from web.skills import skill_dashboard_snapshot, DashboardSnapshotRequest


@pytest.mark.anyio
async def test_dashboard_snapshot_contract(monkeypatch):
    import numpy as np
    import pandas as pd
    from brokers.base import Quote

    dates = pd.date_range("2026-10-01", periods=30, freq="15min")
    df = pd.DataFrame(
        {
            "open": np.linspace(24800, 25000, 30),
            "high": np.linspace(24850, 25050, 30),
            "low": np.linspace(24750, 24950, 30),
            "close": np.linspace(24820, 25020, 30),
            "volume": [100000] * 30,
        },
        index=dates,
    )
    q = Quote(symbol="NIFTY", last_price=25020.0, change=120.0, change_pct=0.48, volume=500000)
    monkeypatch.setattr("market.quotes.get_ltp", lambda *a, **kw: 25020.0)
    monkeypatch.setattr(
        "market.quotes.get_quote",
        lambda *a, **kw: {"NSE:NIFTY 50": q, "NIFTY": q, "NSE:NIFTY": q},
    )
    monkeypatch.setattr("market.history.get_historical_data", lambda *a, **kw: df)

    req = DashboardSnapshotRequest(
        symbol="NIFTY", exchange="NSE", timeframe="15m", force_refresh=True
    )
    res = await skill_dashboard_snapshot(req)
    assert res is not None
    assert "status" in res and res["status"] == "ok"
    data = res["data"]
    assert data["terminal_contract_version"] == 2
    assert data["symbol"] == "NIFTY"
    assert data["ltp"] > 0
    setup = data["automated_setup"]
    assert setup is not None
    for field in ["entry", "stop_loss", "target_1", "target_2"]:
        assert field in setup
        assert setup[field] is not None
        assert setup[field] > 0


@pytest.mark.anyio
async def test_dashboard_snapshot_resilience_when_no_history(monkeypatch):
    """
    Regression test ensuring that when historical data is unavailable or insufficient,
    vol_pct and atr_val are handled defensively without raising UnboundLocalError or TypeError.
    """
    import market.history
    from brokers.base import Quote

    q = Quote(symbol="RELIANCE", last_price=2850.0, change=15.0, change_pct=0.5, volume=100000)
    monkeypatch.setattr("market.quotes.get_ltp", lambda *a, **kw: 2850.0)
    monkeypatch.setattr(
        "market.quotes.get_quote",
        lambda *a, **kw: {"NSE:RELIANCE": q, "RELIANCE": q},
    )
    monkeypatch.setattr(market.history, "get_historical_data", lambda *args, **kwargs: None)
    monkeypatch.setattr("analysis.fundamental.analyse", lambda *a, **kw: None)
    monkeypatch.setattr("analysis.forensic.audit_forensics", lambda *a, **kw: None)
    monkeypatch.setattr("analysis.multibagger.scan_multibagger_opportunity", lambda *a, **kw: None)

    req = DashboardSnapshotRequest(
        symbol="RELIANCE", exchange="NSE", timeframe="15m", force_refresh=True
    )
    assert req.force_refresh is True
    res = await skill_dashboard_snapshot(req)
    assert res is not None
    assert "status" in res and res["status"] == "ok"
    data = res["data"]
    assert "personas" in data
    personas = data["personas"]
    assert len(personas) >= 1
    # Check Taleb persona (honest-gaps contract: unavailable history -> UNAVAILABLE, confidence=None)
    taleb = next((p for p in personas if p["id"] == "taleb"), None)
    assert taleb is not None
    assert taleb["verdict"] == "UNAVAILABLE"
    assert taleb["confidence"] is None
    assert taleb["metrics"]["ATR Vol"] == "Unavailable"


def test_dashboard_snapshot_ignores_none_persona_confidence():
    """
    Regression test ensuring personas with confidence=None (unavailable data) do not
    crash dashboard_snapshot assembly with TypeError during progress calculation.
    """
    from types import SimpleNamespace
    from web.services.dashboard_snapshot.context import build_context_and_assemble_payload

    q = SimpleNamespace(
        symbol="NIFTY",
        last_price=25000.0,
        change=50.0,
        change_pct=0.2,
        volume=100000,
        source="REST",
        provider="fyers",
        data_state="LIVE",
        received_at=None,
    )
    personas = [
        {"id": "minervini", "name": "Minervini", "confidence": 80, "verdict": "BULLISH"},
        {"id": "buffett", "name": "Buffett", "confidence": None, "verdict": "UNAVAILABLE"},
    ]
    persona_lookup = {p["id"]: p for p in personas}

    payload = build_context_and_assemble_payload(
        atr_val=150.0,
        cache_key="test:NIFTY:15m",
        councils=[],
        cur_ltp=25000.0,
        cur_vwap=24950.0,
        df=None,
        effective_atr=150.0,
        exch="NSE",
        live_tickers=[],
        max_pain_val=None,
        ms_report=None,
        pcr_val=None,
        persona_lookup=persona_lookup,
        personas=personas,
        q_obj=q,
        quotes_map={"NIFTY": q},
        setup_sym="NIFTY",
        sym="NIFTY",
        tf="15m",
        vp_report=None,
        watchlist=[],
    )
    assert payload["automated_setup"] is not None
    assert 0 <= payload["automated_setup"]["progress"] <= 100
