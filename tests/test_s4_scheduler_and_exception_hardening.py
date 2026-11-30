"""Phase S4 tests: scan_scheduler decomposition & pretrade/lifecycle exception telemetry."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import patch

from engine.pretrade import (
    _gate_fno_ban_period,
    _gate_portfolio_risk,
    get_pretrade_exception_telemetry,
)
from engine.scan_scheduler import (
    compute_segment_burst_cooldown,
    select_pacing_retry_candidates,
    should_run_detector,
)


def test_scan_scheduler_cadence_and_cooldown_logic(monkeypatch):
    # Outside test runner mode, enforces exact cadence intervals
    monkeypatch.setenv("CHANAKYA_TESTING", "0")
    monkeypatch.setenv("DEPLOY_MODE", "live")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    last_run: dict[str, float] = {}
    lock = threading.Lock()
    assert should_run_detector(last_run, "darvas", 60.0, lock=lock, now_epoch=1000.0) is True
    assert should_run_detector(last_run, "darvas", 60.0, lock=lock, now_epoch=1030.0) is False
    assert should_run_detector(last_run, "darvas", 60.0, lock=lock, now_epoch=1060.0) is True

    # Cooldown calculations
    assert (
        compute_segment_burst_cooldown(segment="FNO_INDEX", confidence=92, is_pure_equity_fit=False)
        == 0.0
    )
    assert (
        compute_segment_burst_cooldown(segment="FNO_INDEX", confidence=80, is_pure_equity_fit=False)
        == 15.0
    )
    assert (
        compute_segment_burst_cooldown(segment="STOCK_FNO", confidence=80, is_pure_equity_fit=False)
        == 45.0
    )
    assert (
        compute_segment_burst_cooldown(segment="STOCK_FNO", confidence=70, is_pure_equity_fit=True)
        == 0.0
    )

    alerts = [
        SimpleNamespace(
            is_invalidated=False,
            is_archived=False,
            stage="IGNITED",
            telegram_dispatched=False,
            telegram_suppression_reason="Telegram pacing throttle active (15s)",
            created_at="2026-11-30 10:00:00 IST",
        ),
        SimpleNamespace(
            is_invalidated=True,
            is_archived=False,
            stage="IGNITED",
            telegram_dispatched=False,
            telegram_suppression_reason="Telegram pacing throttle active (15s)",
            created_at="2026-11-30 10:00:00 IST",
        ),
    ]
    picked = select_pacing_retry_candidates(alerts, "2026-11-30")
    assert len(picked) == 1


def test_pretrade_records_structured_exception_telemetry():
    before = get_pretrade_exception_telemetry().get("fno_ban_period", 0)
    with patch("market.fno_ban.evaluate_mwpl_risk_tier", side_effect=RuntimeError("mwpl down")):
        res = _gate_fno_ban_period("SAIL", "OPT", side="BUY")
    assert res.passed is True
    assert "mwpl down" in (res.details or {}).get("degraded_warning", "")
    after = get_pretrade_exception_telemetry().get("fno_ban_period", 0)
    assert after == before + 1

    before_pg = get_pretrade_exception_telemetry().get("portfolio_greek_cap", 0)
    with patch(
        "engine.portfolio_greeks.calculate_portfolio_greeks", side_effect=OSError("broker down")
    ):
        res_pg, warns = _gate_portfolio_risk(
            side="BUY",
            symbol="NIFTY",
            quantity=65,
            ltp=150.0,
            portfolio_value=500000.0,
            daily_pnl=0.0,
            open_positions=[],
            max_net_delta_nifty_eq=5.0,
        )
    assert res_pg.passed is True
    assert any("Portfolio Greek cap degraded" in w for w in warns)
    assert get_pretrade_exception_telemetry().get("portfolio_greek_cap", 0) == before_pg + 1
