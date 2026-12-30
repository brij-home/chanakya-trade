"""Tests for Dec 30 completed-EOD health clock, INOXWIND universe exit, and EOD write provenance."""

from __future__ import annotations

from datetime import date, datetime, time as dtime

from analysis.universe import THEMATIC_PRESETS
from config.constants import IST
from market.calendar import get_latest_completed_trading_day
from market.instruments import is_derivative_eligible


def test_get_latest_completed_trading_day_respects_publish_cutoff() -> None:
    midday = datetime(2026, 12, 30, 12, 0, tzinfo=IST)
    after_eod = datetime(2026, 12, 30, 16, 30, tzinfo=IST)
    eve_before_udiff = datetime(2026, 12, 30, 20, 0, tzinfo=IST)
    after_udiff = datetime(2026, 12, 30, 21, 15, tzinfo=IST)

    assert get_latest_completed_trading_day(midday, exchange="NSE") == date(2026, 12, 29)
    assert get_latest_completed_trading_day(after_eod, exchange="NSE") == date(2026, 12, 30)
    assert get_latest_completed_trading_day(
        eve_before_udiff, exchange="NSE", publish_after=dtime(21, 0)
    ) == date(2026, 12, 29)
    assert get_latest_completed_trading_day(
        after_udiff, exchange="NSE", publish_after=dtime(21, 0)
    ) == date(2026, 12, 30)


def test_inoxwind_removed_from_fno_universe_and_ineligible() -> None:
    assert "INOXWIND" not in THEMATIC_PRESETS["fno_universe"]["symbols"]
    assert is_derivative_eligible("INOXWIND", as_of=date(2026, 12, 30)) is False
    # GODFRYPHLP stays eligible until 2027-01-27 (NSE/FAOP/77541)
    assert "GODFRYPHLP" in THEMATIC_PRESETS["fno_universe"]["symbols"]
    assert is_derivative_eligible("GODFRYPHLP", as_of=date(2026, 12, 30)) is True
