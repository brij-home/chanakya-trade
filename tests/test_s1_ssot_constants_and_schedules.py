"""Phase S1 tests: Centralized risk-free constant, discovery policy authority, and schedule cutoffs."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pytest

from config.constants import IST, RBI_GSEC_YIELD_10Y_PCT, RISK_FREE_RATE
from config.discovery_policy import get_discovery_policy
from engine.alert_model import AutoAlert


def test_risk_free_rate_ssot_imported_everywhere():
    import analysis.dcf as dcf
    import analysis.gex as gex
    import analysis.options as a_opt
    import engine.options_backtest as opt_bt
    import engine.options_optimizer as opt_opt
    import inspect

    # 29 Dec 2026 baseline: 91d T-bill ~6.11% (RBI Repo 6.00% eff. 2026-12-04), 10Y G-Sec ~7.29%
    assert RISK_FREE_RATE == pytest.approx(0.0611)
    assert RBI_GSEC_YIELD_10Y_PCT == pytest.approx(7.29)
    assert gex.RISK_FREE_RATE == RISK_FREE_RATE
    assert a_opt.RISK_FREE_RATE == RISK_FREE_RATE
    assert opt_bt.RISK_FREE_RATE == RISK_FREE_RATE
    assert dcf.RISK_FREE_RATE == RBI_GSEC_YIELD_10Y_PCT
    sig = inspect.signature(opt_opt.calculate_black_scholes_greeks)
    assert sig.parameters["risk_free_rate"].default == RISK_FREE_RATE


def test_alert_model_eta_label_uses_rule_schedule_for_intraday(monkeypatch):
    # Pre-Dec 7, 2026: squareoff cutoff is 15:15 IST
    pre_dt = datetime(2026, 11, 20, 10, 30, tzinfo=IST)
    with patch("config.constants.now_ist", return_value=pre_dt):
        a_pre = AutoAlert(
            alert_id="s1-eta-pre",
            alert_type="INDEX_CALL_SETUP",
            stage="IGNITED",
            symbol="NIFTY",
            exchange="NFO",
            direction="BULLISH",
            headline="Test",
            summary="Test",
            ltp=24500.0,
            trigger_level=24500.0,
            target_level=24700.0,
            stop_loss=24400.0,
            segment="FNO_INDEX",
            time_horizon="INTRADAY",
            created_at=pre_dt.isoformat(),
        )
        assert a_pre.eta_label == "Today 15:15 IST"

    # Post-Dec 7, 2026: non-expiring derivatives squareoff cutoff is 15:30 IST
    post_dt = datetime(2026, 12, 10, 10, 30, tzinfo=IST)
    with patch("config.constants.now_ist", return_value=post_dt):
        a_post = AutoAlert(
            alert_id="s1-eta-post",
            alert_type="INDEX_CALL_SETUP",
            stage="IGNITED",
            symbol="NIFTY",
            exchange="NFO",
            direction="BULLISH",
            headline="Test",
            summary="Test",
            ltp=24500.0,
            trigger_level=24500.0,
            target_level=24700.0,
            stop_loss=24400.0,
            segment="FNO_INDEX",
            time_horizon="INTRADAY",
            created_at=post_dt.isoformat(),
        )
        assert a_post.eta_label == "Today 15:30 IST"


def test_auto_alert_engine_uses_discovery_policy_not_raw_env(monkeypatch):
    from engine.auto_alert_engine import AutoAlertEngine

    monkeypatch.setenv("SESSION_FOCUS_MODE", "FNO_PRIORITY")
    assert get_discovery_policy().profile == "FNO_PRIORITY"

    eng = AutoAlertEngine.__new__(AutoAlertEngine)
    called: list[str] = []
    monkeypatch.setattr(
        "engine.auto_alert_engine.get_current_ist_session",
        lambda: {"equity_nfo": True, "currency": True, "commodity": False},
    )
    monkeypatch.setattr(eng, "scan_equity_nfo_now", lambda: called.append("eq") or [])
    monkeypatch.setattr(eng, "scan_currency_now", lambda: called.append("curr") or [])
    monkeypatch.setattr(eng, "scan_commodities_now", lambda: called.append("comm") or [])
    monkeypatch.setattr(eng, "scan_crypto_now", lambda: called.append("cry") or [])

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("CHANAKYA_TESTING", "0")
    monkeypatch.setenv("DEPLOY_MODE", "live")
    eng.scan_fresh_signals_now(segment="AUTO")
    assert called == ["eq"]
