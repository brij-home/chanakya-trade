"""Wave 30 regression tests: Dec-2026 / Jan-2027 lot revisions and unified asset-class SSOT."""

from __future__ import annotations

from datetime import date

import pytest

from config.market_universes import (
    CDS_CURRENCY_SYMBOLS,
    CRYPTO_SYMBOLS,
    EXTENDED_FNO_INDEX_SYMBOLS,
    FNO_EQUITY_SYMBOLS,
    FNO_INDEX_SYMBOLS,
    MCX_COMMODITY_SYMBOLS,
    is_interest_rate_derivative,
)
import config.taxonomy as tax
from market.instruments import (
    COMMODITY_SYMBOLS,
    CRYPTO_SYMBOLS as INST_CRYPTO_SYMBOLS,
    CURRENCY_SYMBOLS,
    STANDARD_LOT_SIZES,
    classify_asset_class,
    get_fno_lot_size,
    is_derivative_eligible,
    resolve_canonical_instrument,
)
from market.rule_schedule import JAN_2027_LOT_REVISIONS, effective_lot_size


@pytest.mark.parametrize(
    ("symbol", "expected_class", "expected_exchange", "expected_segment"),
    [
        ("NIFTY", "INDEX", "NSE", "INDEX"),
        ("BSE:FOCIT", "INDEX", "BSE", "INDEX"),
        ("NSE:NIFTYFPI", "INDEX", "NSE", "INDEX"),
        ("NFO:NIFTY27JAN26000CE", "INDEX_OPTION", "NFO", "FNO"),
        ("BFO:SENSEX27JAN84000PE", "INDEX_OPTION", "BFO", "FNO"),
        ("NFO:BANKNIFTY26DECFUT", "INDEX_FUTURE", "NFO", "FNO"),
        ("RELIANCE", "EQUITY", "NSE", "EQUITY"),
        ("NFO:HDFCBANK26DEC750CE", "STOCK_OPTION", "NFO", "FNO"),
        ("NFO:HDFCBANK27JAN750CE", "STOCK_OPTION", "NFO", "FNO"),
        ("NFO:TCS27JANFUT", "STOCK_FUTURE", "NFO", "FNO"),
        ("MCX:GOLD", "COMMODITY", "MCX", "COMMODITY"),
        ("MCX:CRUDEOIL26DECFUT", "COMMODITY_FUTURE", "MCX", "COMMODITY"),
        ("MCX:GOLD26DEC75000CE", "COMMODITY_OPTION", "MCX", "COMMODITY"),
        ("USDINR", "CURRENCY_FUTURE", "CDS", "CURRENCY"),
        ("CDS:EURUSD26DECFUT", "CURRENCY_FUTURE", "CDS", "CURRENCY"),
        ("CDS:633GS203526DECFUT", "INTEREST_RATE", "CDS", "INTEREST_RATE"),
        ("CDS:91DTB", "INTEREST_RATE", "CDS", "INTEREST_RATE"),
        ("BTCUSDT", "CRYPTO", "CRYPTO", "CRYPTO"),
        ("CRYPTO:ETH-PERP", "CRYPTO", "CRYPTO", "CRYPTO"),
    ],
)
def test_canonical_asset_class_separation(
    symbol: str,
    expected_class: str,
    expected_exchange: str,
    expected_segment: str,
) -> None:
    inst = resolve_canonical_instrument(symbol)
    assert classify_asset_class(symbol) == expected_class
    assert inst.exchange == expected_exchange
    assert inst.segment == expected_segment


def test_universe_sets_derive_from_single_ssot() -> None:
    assert COMMODITY_SYMBOLS == MCX_COMMODITY_SYMBOLS
    assert tax.MCX_COMMODITY_SYMBOLS == MCX_COMMODITY_SYMBOLS
    assert INST_CRYPTO_SYMBOLS == CRYPTO_SYMBOLS
    assert tax.CRYPTO_SYMBOLS == CRYPTO_SYMBOLS
    expected_fx = frozenset(s for s in CDS_CURRENCY_SYMBOLS if "/" not in s)
    assert CURRENCY_SYMBOLS == expected_fx
    assert tax.CDS_CURRENCY_SYMBOLS == expected_fx
    assert len(FNO_INDEX_SYMBOLS) == 7
    assert len(FNO_EQUITY_SYMBOLS) == 224
    assert {
        "CUPID",
        "GROWW",
        "HBLENGINE",
        "LENSKART",
        "LLOYDSME",
        "TDPOWERSYS",
        "WOCKPHARMA",
    }.issubset(FNO_EQUITY_SYMBOLS)
    assert "INOXWIND" not in FNO_EQUITY_SYMBOLS
    assert {"FOCIT", "NIFTYFPI"}.issubset(EXTENDED_FNO_INDEX_SYMBOLS)
    assert is_interest_rate_derivative("CDS:633GS203526DECFUT") is True
    assert is_interest_rate_derivative("91DTB") is True
    assert is_interest_rate_derivative("ONMIBOR") is True
    assert is_interest_rate_derivative("USDINR") is False
    assert tax.classify_alert_segment({"symbol": "CDS:633GS203526DECFUT"}) == "CURRENCY"


def test_jan_2027_effective_dated_lot_revisions() -> None:
    # 35 stock F&O revisions (NSE/FAOP/76657) + SENSEX (BSE Notice 20260930-58)
    assert len(JAN_2027_LOT_REVISIONS) == 36
    assert STANDARD_LOT_SIZES["FOCIT"] == 45
    assert is_derivative_eligible("FOCIT", as_of=date(2026, 12, 21)) is True
    assert is_derivative_eligible("BAJAJHLDNG", as_of=date(2026, 12, 21)) is False
    assert is_derivative_eligible("IEX", as_of=date(2026, 12, 21)) is False
    assert is_derivative_eligible("IREDA", as_of=date(2026, 12, 21)) is False
    assert is_derivative_eligible("POLYCAB", as_of=date(2026, 12, 21)) is True

    # Verify Dec 2026 keeps legacy lots and Jan 2027+ applies revised lots
    checks = [
        ("SENSEX", 20, 25),
        ("BOSCHLTD", 25, 300),
        ("HDFCBANK", 650, 750),
        ("INFY", 400, 500),
        ("ITC", 1725, 1975),
        ("TCS", 225, 250),
        ("IDEA", 71475, 36125),
        ("BHEL", 2625, 1250),
        ("PAYTM", 725, 325),
        ("CHOLAFIN", 625, 300),
        ("VEDL", 1150, 1975),
    ]
    for sym, dec_lot, jan_lot in checks:
        assert get_fno_lot_size(sym, expiry_date=date(2026, 12, 29)) == dec_lot
        assert get_fno_lot_size(sym, expiry_date=date(2027, 1, 25)) == jan_lot
        assert effective_lot_size(sym, date(2026, 12, 31), dec_lot) == dec_lot
        assert effective_lot_size(sym, date(2027, 1, 1), dec_lot) == jan_lot

    # Real futures & option tickers carry expiry cleanly into lot resolution
    assert resolve_canonical_instrument("NFO:TCS26DECFUT").lot_size == 225
    assert resolve_canonical_instrument("NFO:TCS27JANFUT").lot_size == 250
    assert resolve_canonical_instrument("NFO:HDFCBANK26DEC750CE").lot_size == 650
    assert resolve_canonical_instrument("NFO:HDFCBANK27JAN750CE").lot_size == 750
    assert resolve_canonical_instrument("BFO:SENSEX26DEC84000CE").lot_size == 20
    assert resolve_canonical_instrument("BFO:SENSEX27JAN84000CE").lot_size == 25
    assert resolve_canonical_instrument("SENSEX50").lot_size != 25
