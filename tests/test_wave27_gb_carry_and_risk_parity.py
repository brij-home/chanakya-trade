"""Wave 27 tests: Default-OFF SHADOW GAMMA_BLAST_30M_CARRY sleeve & SSOT policy invariants."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from config.constants import IST
from config.quant_policy import (
    GAMMA_BLAST_30M_LONG_DELTA,
    GAMMA_BLAST_30M_MIN_DTE,
    GAMMA_BLAST_30M_RISK_WEIGHT,
    GAMMA_BLAST_30M_SHORT_DELTA,
    GAMMA_BLAST_30M_SL_FRAC,
    GAMMA_BLAST_30M_TP_MULT,
    GAMMA_BLAST_30M_TRAIL_BARS,
    S2_SL_CREDIT_MULT,
    is_gamma_blast_carry_enabled,
)
from engine.detectors.gamma_blast_carry import detect_gamma_blast_30m_carry


def test_quant_policy_ssot_constants_and_default_off_flag(monkeypatch):
    monkeypatch.delenv("GAMMA_BLAST_30M_CARRY_ENABLED", raising=False)
    assert is_gamma_blast_carry_enabled() is False
    assert S2_SL_CREDIT_MULT == 0.70
    assert GAMMA_BLAST_30M_MIN_DTE >= 1
    assert GAMMA_BLAST_30M_LONG_DELTA > GAMMA_BLAST_30M_SHORT_DELTA > 0
    assert 0.0 < GAMMA_BLAST_30M_SL_FRAC < 1.0
    assert GAMMA_BLAST_30M_TP_MULT > 1.5
    assert GAMMA_BLAST_30M_TRAIL_BARS in (4, 6)
    assert 0.0 < GAMMA_BLAST_30M_RISK_WEIGHT <= 1.0

    monkeypatch.setenv("GAMMA_BLAST_30M_CARRY_ENABLED", "1")
    assert is_gamma_blast_carry_enabled() is True


def test_gamma_blast_30m_carry_fail_closed_when_flag_off_or_0dte(monkeypatch):
    monkeypatch.delenv("GAMMA_BLAST_30M_CARRY_ENABLED", raising=False)
    idx = pd.date_range("2026-12-15 09:15", periods=60, freq="30min")
    df = pd.DataFrame(
        {
            "open": np.linspace(25000, 25200, 60),
            "high": np.linspace(25020, 25240, 60),
            "low": np.linspace(24990, 25190, 60),
            "close": np.linspace(25010, 25235, 60),
            "volume": np.full(60, 5000.0),
        },
        index=idx,
    )
    now_dt = datetime(2026, 12, 15, 13, 30, tzinfo=IST)
    # Default-OFF returns None
    assert (
        detect_gamma_blast_30m_carry(
            symbol="NIFTY",
            spot=25235.0,
            bars_5m_or_30m=df,
            chain_contracts=[{"strike": 25200, "option_type": "CE", "ltp": 120.0}],
            expiry_date="2026-12-22",
            iv_atm=14.5,
            now_dt=now_dt,
        )
        is None
    )
    # Even when force-enabled, 0DTE expiry is strictly blocked (never overlaps GG4 0DTE)
    assert (
        detect_gamma_blast_30m_carry(
            symbol="NIFTY",
            spot=25235.0,
            bars_5m_or_30m=df,
            chain_contracts=[{"strike": 25200, "option_type": "CE", "ltp": 120.0}],
            expiry_date="2026-12-15",
            iv_atm=14.5,
            now_dt=now_dt,
            force_enabled=True,
        )
        is None
    )
    # Non-index equity symbol rejected cleanly
    assert (
        detect_gamma_blast_30m_carry(
            symbol="RELIANCE",
            spot=2900.0,
            bars_5m_or_30m=df,
            chain_contracts=[{"strike": 2900, "option_type": "CE", "ltp": 50.0}],
            expiry_date=(date(2026, 12, 15) + timedelta(days=7)).isoformat(),
            iv_atm=22.0,
            now_dt=now_dt,
            force_enabled=True,
        )
        is None
    )
