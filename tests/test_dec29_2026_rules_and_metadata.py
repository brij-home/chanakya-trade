"""Regression tests for 29 Dec 2026 verified market rules, FYERS Prime updates & metadata diagnostics."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from agent.llm_policy import get_model_deadline_warnings
from brokers.base import UserProfile
from config.constants import IST, RBI_GSEC_YIELD_10Y_PCT, RISK_FREE_RATE
from config.quant_policy import get_macro_rates
from engine.charges import calculate_transaction_charges
from engine.data_health_contract import evaluate_data_health_contract
from market.calendar import (
    get_holiday_calendar_status,
    is_market_open,
    is_trading_holiday,
)
from market.rule_schedule import get_scheduled_fno_universe_events


def test_bse_fee_revision_2027_01_01_boundary() -> None:
    """BSE Notices 20261217-21 (cash ₹375->₹300/Cr) & 20261217-22 (options ₹3,250->₹3,550/Cr)."""
    cash_pre = calculate_transaction_charges(
        price=1000.0,
        quantity=1000,
        segment="EQUITY_INTRADAY",
        side="BUY",
        exchange="BSE",
        trade_date=date(2026, 12, 31),
    )
    cash_post = calculate_transaction_charges(
        price=1000.0,
        quantity=1000,
        segment="EQUITY_INTRADAY",
        side="BUY",
        exchange="BSE",
        trade_date=date(2027, 1, 1),
    )
    # ₹10,00,000 turnover: 0.00375% = ₹37.50, 0.003% = ₹30.00
    assert cash_pre.exchange_charges == Decimal("37.50")
    assert cash_post.exchange_charges == Decimal("30.00")

    opt_pre = calculate_transaction_charges(
        price=100.0,
        quantity=1000,
        segment="OPTIONS",
        side="BUY",
        exchange="BSE",
        trade_date=date(2026, 12, 31),
    )
    opt_post = calculate_transaction_charges(
        price=100.0,
        quantity=1000,
        segment="OPTIONS",
        side="BUY",
        exchange="BSE",
        trade_date=date(2027, 1, 1),
    )
    # ₹1,00,000 premium turnover: 0.0325% = ₹32.50, 0.0355% = ₹35.50
    assert opt_pre.exchange_charges == Decimal("32.50")
    assert opt_post.exchange_charges == Decimal("35.50")


def test_fyers_prime_api_brokerage_2026_12_24_boundary() -> None:
    """FYERS Prime API brokerage dropped ₹15 -> ₹10 eff. 2026-12-24; Web/App stay ₹15."""
    pre = calculate_transaction_charges(
        price=100.0,
        quantity=65,
        segment="OPTIONS",
        side="BUY",
        broker="FYERS",
        broker_plan="PRIME",
        order_channel="API",
        trade_date=date(2026, 12, 23),
    )
    post_api = calculate_transaction_charges(
        price=100.0,
        quantity=65,
        segment="OPTIONS",
        side="BUY",
        broker="FYERS",
        broker_plan="PRIME",
        order_channel="API",
        trade_date=date(2026, 12, 24),
    )
    post_web = calculate_transaction_charges(
        price=100.0,
        quantity=65,
        segment="OPTIONS",
        side="BUY",
        broker="FYERS",
        broker_plan="PRIME",
        order_channel="WEB",
        trade_date=date(2026, 12, 24),
    )
    assert pre.brokerage == Decimal("15.00")
    assert post_api.brokerage == Decimal("10.00")
    assert post_web.brokerage == Decimal("15.00")


def test_record_execution_tco_respects_recorded_at_date(tmp_path, monkeypatch) -> None:
    """record_execution_tco passes recorded_at date to charges engine instead of always today."""
    from engine import order_lifecycle as ol
    from engine.oms_core.ops_metrics import record_execution_tco

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(tmp_path / "tco_data"))
    ol.close_orders_db()
    try:
        ol._init_orders_db()
        pre_row = record_execution_tco(
            order_id="TCO-PRE",
            account_id="ACC-T",
            symbol="NIFTY26DEC24500CE",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=100.0,
            fill_price=100.0,
            broker="FYERS",
            broker_plan="PRIME",
            recorded_at="2026-12-23T11:00:00+05:30",
        )
        post_row = record_execution_tco(
            order_id="TCO-POST",
            account_id="ACC-T",
            symbol="NIFTY26DEC24500CE",
            segment="OPTIONS",
            side="BUY",
            quantity=65,
            arrival_price=100.0,
            fill_price=100.0,
            broker="FYERS",
            broker_plan="PRIME",
            recorded_at="2026-12-29T11:00:00+05:30",
        )
        assert pre_row["brokerage_inr"] == pytest.approx(15.0)
        assert post_row["brokerage_inr"] == pytest.approx(10.0)
    finally:
        ol.close_orders_db()


def test_calendar_2027_new_year_mcx_morning_only_and_diwali_truthful() -> None:
    """MCX/TRD/719/2026: 2027-01-01 MCX morning OPEN / evening CLOSED; 2027-10-29 holiday True."""
    assert get_holiday_calendar_status(2027)["verified"] is True

    # New Year's Day 2027 (Friday): equity/NFO open, MCX morning open, MCX evening closed
    assert is_trading_holiday(date(2027, 1, 1), "NSE") is False
    assert is_market_open("NSE", ref_dt=datetime(2027, 1, 1, 11, 0, tzinfo=IST)) is True
    assert is_market_open("MCX", ref_dt=datetime(2027, 1, 1, 11, 0, tzinfo=IST)) is True
    assert is_market_open("MCX", ref_dt=datetime(2027, 1, 1, 18, 0, tzinfo=IST)) is False
    assert (
        is_trading_holiday(
            date(2027, 1, 1), "MCX", ref_time=datetime(2027, 1, 1, 18, 0, tzinfo=IST).time()
        )
        is True
    )
    assert (
        is_trading_holiday(
            date(2027, 1, 1), "MCX", ref_time=datetime(2027, 1, 1, 11, 0, tzinfo=IST).time()
        )
        is False
    )

    # Diwali 2027 (Muhurat timing TBD by exchange): regular NSE session truthfully reported closed
    assert is_trading_holiday(date(2027, 10, 29), "NSE") is True
    assert is_market_open("NSE", ref_dt=datetime(2027, 10, 29, 18, 30, tzinfo=IST)) is False


def test_scheduled_fno_universe_events_dec2026_jan2027() -> None:
    ev_29 = get_scheduled_fno_universe_events(date(2026, 12, 29))
    excl = {x["symbol"]: x for x in ev_29["exclusions"]}
    adds = {x["symbol"]: x for x in ev_29["additions"]}
    assert excl["INOXWIND"]["status"] == "UPCOMING"
    assert excl["INOXWIND"]["days_remaining"] == 1
    assert excl["GODFRYPHLP"]["effective_date"] == "2027-01-27"
    assert set(adds) == {"GESHIP", "HSCL", "MEESHO", "OLAELEC", "THERMAX", "TMCV", "WELCORP"}

    ev_30 = get_scheduled_fno_universe_events(date(2026, 12, 30))
    excl_30 = {x["symbol"]: x for x in ev_30["exclusions"]}
    assert excl_30["INOXWIND"]["status"] == "EFFECTIVE"


def test_macro_rates_dec29_and_profile_is_prime() -> None:
    assert RISK_FREE_RATE == pytest.approx(0.0611)
    assert RBI_GSEC_YIELD_10Y_PCT == pytest.approx(7.29)
    assert get_macro_rates(date(2026, 12, 29)).gsec_10y_pct == 7.29
    assert get_macro_rates(date(2026, 12, 10)).gsec_10y_pct == 7.22

    # UserProfile defaults is_prime to None when broker does not supply it
    p_default = UserProfile(user_id="U1", name="Test", email="a@b.c", broker="Fyers")
    assert p_default.is_prime is None

    # FyersAPI.get_profile maps boolean is_prime without guessing
    from brokers.fyers import FyersAPI

    api = FyersAPI.__new__(FyersAPI)
    api._profile = None
    api._token_ts = 0.0
    api._is_token_expired = lambda ts: False
    api.is_authenticated = lambda: True
    api._handle_auth_failure = lambda failed_ts=0.0: False
    fake_sdk = MagicMock()
    fake_sdk.get_profile.return_value = {
        "s": "ok",
        "data": {"fy_id": "FY1", "name": "Owner", "email_id": "x@y.z", "is_prime": True},
    }
    api._get_fyers = lambda: fake_sdk
    import brokers.fyers_parts.transport as tr

    orig_cb = tr._facade_circuit_breaker
    orig_rl = tr._facade_rate_limiter
    try:
        cb = MagicMock()
        cb.is_tripped.return_value = False
        rl = MagicMock()
        rl.acquire.return_value = True
        tr._facade_circuit_breaker = lambda: cb
        tr._facade_rate_limiter = lambda: rl
        prof = api.get_profile()
        assert prof.is_prime is True
    finally:
        tr._facade_circuit_breaker = orig_cb
        tr._facade_rate_limiter = orig_rl


def test_llm_deadline_warnings_and_data_health_diagnostics(tmp_path, monkeypatch) -> None:
    import sqlite3

    import pandas as pd

    warnings = {w["code"]: w for w in get_model_deadline_warnings(date(2026, 12, 29))}
    assert "GEMINI_38_FLASH_PROMO_END" in warnings
    assert "GEMINI_4_CACHE_WRITE_SURCHARGE" in warnings
    assert "OPENAI_GPT4O_SHUTDOWN" in warnings
    assert "GEMINI_31_FLASH_LITE_RETIREMENT" in warnings
    assert warnings["GEMINI_31_FLASH_LITE_RETIREMENT"]["effective_date"] == "2027-05-07"

    data_root = tmp_path / "health_data"
    data_root.mkdir(parents=True, exist_ok=True)
    eod_con = sqlite3.connect(data_root / "eod_bars.db")
    eod_con.execute("CREATE TABLE ohlcv_daily (symbol TEXT, date TEXT)")
    eod_con.execute("INSERT INTO ohlcv_daily VALUES ('FINNIFTY', '2026-12-21')")
    eod_con.commit()
    eod_con.close()

    iv_con = sqlite3.connect(data_root / "iv_history.db")
    iv_con.execute("CREATE TABLE iv_daily_surface (source_provenance TEXT, session_date TEXT)")
    iv_con.execute("INSERT INTO iv_daily_surface VALUES ('LIVE_CHAIN', '2026-12-24')")
    iv_con.commit()
    iv_con.close()

    # Verify _check_udiff_lake checks each exchange (so BFO cannot mask lagging NFO)
    fo_nfo = data_root / "warehouse" / "lake" / "udiff_fo" / "exchange=NFO" / "year=2026"
    fo_bfo = data_root / "warehouse" / "lake" / "udiff_fo" / "exchange=BFO" / "year=2026"
    fo_nfo.mkdir(parents=True, exist_ok=True)
    fo_bfo.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"ts": [pd.Timestamp("2026-12-28")]}).to_parquet(fo_nfo / "part-1.parquet")
    pd.DataFrame({"ts": [pd.Timestamp("2026-12-29")]}).to_parquet(fo_bfo / "part-1.parquet")

    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(data_root))
    # Check post-21:00 IST when exchange UDiFF F&O Bhavcopies (incl. expiry drops) are due.
    res = evaluate_data_health_contract(now_dt=datetime(2026, 12, 29, 21, 30, tzinfo=IST))
    assert res["checks_total"] == 9
    assert res["checks"]["udiff_lake"]["latest"]["udiff_fo"] == "2026-12-28"
    assert res["checks"]["udiff_lake"]["by_exchange"]["udiff_fo:NFO"] == "2026-12-28"
    assert res["checks"]["udiff_lake"]["by_exchange"]["udiff_fo:BFO"] == "2026-12-29"
    assert "udiff_fo:NFO" in res["checks"]["udiff_lake"]["stale_datasets"]
    diag = res.get("diagnostics", {})
    for key in (
        "extended_index_eod",
        "iv_surface_by_provenance",
        "exchange_caches",
        "scheduled_fno_changes",
        "upcoming_deadlines",
    ):
        assert key in diag
    assert diag["extended_index_eod"]["FINNIFTY"] == "2026-12-21"
    assert diag["iv_surface_by_provenance"][0]["source"] == "LIVE_CHAIN"


def test_charges_module_split_under_800_lines_and_facade_parity() -> None:
    from pathlib import Path
    from engine import charges

    assert len(Path("engine/charges.py").read_text(encoding="utf-8").splitlines()) < 800
    assert (
        len(Path("engine/charges_tax_and_display.py").read_text(encoding="utf-8").splitlines())
        < 800
    )
    tax = charges.calculate_capital_gains_tax(200_000.0, holding_period_days=400)
    assert tax.tax_type == "LTCG"
    assert tax.estimated_tax == pytest.approx(9375.0)
    assert callable(charges.calculate_fo_turnover)
    assert callable(charges.suggest_tax_loss_harvesting)
    assert callable(charges.print_transaction_charges)


def test_udiff_html_guard_and_gap_backfill_skips_existing(monkeypatch) -> None:
    from data.exchange_udiff_sync import ExchangeUDiFFSync, UDiFFSyncResult, _clean_csv_dataframe

    with pytest.raises(ValueError, match="HTML"):
        _clean_csv_dataframe(
            b"<!DOCTYPE html><html><body>Not found</body></html>", filename_hint="bse_fo.csv"
        )

    syncer = ExchangeUDiFFSync()
    called: list[tuple[str, str]] = []
    monkeypatch.setattr(
        syncer,
        "get_existing_dates",
        lambda ds, ex: (
            {"2026-12-29", "2026-12-28"} if (ds, ex) == ("udiff_cm", "NSE") else {"2026-12-28"}
        ),
    )
    monkeypatch.setattr(
        syncer,
        "sync_nse_cm",
        lambda td: (
            called.append(("nse_cm", td.isoformat()))
            or UDiFFSyncResult(td.isoformat(), "NSE", "CM", "OK", 1)
        ),
    )
    monkeypatch.setattr(
        syncer,
        "sync_nse_fo",
        lambda td: (
            called.append(("nse_fo", td.isoformat()))
            or UDiFFSyncResult(td.isoformat(), "NFO", "FO", "OK", 1)
        ),
    )
    monkeypatch.setattr(
        syncer,
        "sync_bse_cm",
        lambda td: (
            called.append(("bse_cm", td.isoformat()))
            or UDiFFSyncResult(td.isoformat(), "BSE", "CM", "OK", 1)
        ),
    )
    monkeypatch.setattr(
        syncer,
        "sync_bse_fo",
        lambda td: (
            called.append(("bse_fo", td.isoformat()))
            or UDiFFSyncResult(td.isoformat(), "BFO", "FO", "OK", 1)
        ),
    )
    syncer.sync_missing_recent_dates(lookback_trading_days=2, as_of=date(2026, 12, 29))
    # Already-present dates must not be re-fetched
    assert ("nse_cm", "2026-12-29") not in called
    assert ("nse_cm", "2026-12-28") not in called
    assert ("nse_fo", "2026-12-28") not in called
    assert ("nse_fo", "2026-12-29") in called


def test_rbi_calendar_hybrid_official_fallback(monkeypatch) -> None:
    import market.events as ev

    monkeypatch.setattr(ev, "_FEEDPARSER_AVAILABLE", False)
    items = ev.get_rbi_calendar()
    assert any(e.date == "2027-02-05" and e.source_entity == "RBI_OFFICIAL_SCHEDULE" for e in items)


def test_env_drift_fyers_prime_mismatch_and_digest(tmp_path, monkeypatch) -> None:
    import json
    from engine.data_health_contract import (
        evaluate_data_health_contract,
        format_data_health_alert_digest,
    )

    user_dir = tmp_path / "user_data"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / ".env").write_text("AI_PROVIDER=gemini\nFYERS_PLAN=PRIME\n", encoding="utf-8")
    (user_dir / "fyers_profile_meta.json").write_text(
        json.dumps({"is_prime": False, "checked_at_ist": "2026-12-29T10:00:00+05:30"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("TRADING_PLATFORM_DATA", str(user_dir))
    monkeypatch.setenv("FYERS_PLAN", "PRIME")

    manifest = evaluate_data_health_contract(now_dt=datetime(2026, 12, 29, 18, 0, tzinfo=IST))
    diag = manifest["diagnostics"]
    assert diag["fyers_prime_verification"]["status"] == "MISMATCH"
    assert diag["env_drift"].get("AI_PROVIDER", {}).get("user") in (None, "gemini")

    digest = format_data_health_alert_digest(manifest, max_days=7)
    assert digest is not None
    assert "BSE_FEE_REVISION" in digest
    assert "INOXWIND" in digest
    assert "MISMATCH" not in digest or "FYERS_PLAN=PRIME vs profile.is_prime=False" in digest
    assert "FYERS_PLAN=PRIME vs profile.is_prime=False" in digest


def test_gemini_defaults_demote_retiring_31_flash_lite() -> None:
    from agent.providers_base import GEMINI_DEFAULT_MODEL
    from agent.providers_gemini import discover_available_gemini_models

    parts = [m.strip() for m in GEMINI_DEFAULT_MODEL.split(",")]
    assert parts.index("gemini-3.5-flash-lite") < parts.index("gemini-3.1-flash-lite")
    assert parts.index("gemini-3.8-flash") < parts.index("gemini-3.1-flash-lite")
    offline = discover_available_gemini_models(api_key="")
    assert offline[0] == "gemini-3.5-flash-lite"
