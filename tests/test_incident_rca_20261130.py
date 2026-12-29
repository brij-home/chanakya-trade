"""Regression tests for 2026-11-30 live incident fixes:
1. OpenAIProvider 401/invalid-api-key quarantine & pool rotation/availability.
2. build_defined_risk_spread inverted short-wing rejection & AutoAlertEngine underlying spot entry_price guard.
3. AutoAlertEngine scan_equity_nfo_now outer _pool_tls.deadline propagation & cooperative budget exits.
4. Anchored VWAP variance clip preventing numpy sqrt RuntimeWarning.
"""

from __future__ import annotations

import os
import threading
import time
import warnings
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest


def _make_test_openai_provider(clients: list[MagicMock]):
    from agent.core import OpenAIProvider

    prov = OpenAIProvider.__new__(OpenAIProvider)
    prov._api_keys = [f"k_{i}" for i in range(len(clients))]
    prov._clients = clients
    prov._client_cooldowns = {}
    prov._client_idx = 0
    prov._pool_lock = threading.Lock()
    prov._last_call_time = 0.0
    prov._min_interval = 0.0
    prov._base_url = "https://api.groq.com/openai/v1"
    prov.model = "qwen/qwen3.8-27b,openai/gpt-oss-120b"
    prov.system_prompt = "sys"
    prov.registry = MagicMock()
    return prov


def test_openai_provider_quarantines_401_key_and_fails_over():
    """HTTP 401 invalid API key must quarantine failed key for 3600s and rotate to valid pooled key."""
    bad_client = MagicMock()
    bad_client.chat.completions.create.side_effect = Exception(
        "Error code: 401 - {'error': {'message': 'Invalid API Key'}}"
    )
    good_msg = SimpleNamespace(content="Valid response from key 2", tool_calls=None)
    good_resp = SimpleNamespace(choices=[SimpleNamespace(message=good_msg, finish_reason="stop")])
    good_client = MagicMock()
    good_client.chat.completions.create.return_value = good_resp

    prov = _make_test_openai_provider([bad_client, good_client])

    with patch("engine.telemetry.record_event"):
        text, tcs = prov._call_round([{"role": "user", "content": "hi"}], tools=None)

    assert text == "Valid response from key 2"
    assert tcs == []
    assert bad_client.chat.completions.create.call_count == 1
    assert good_client.chat.completions.create.call_count == 1
    assert prov._client_cooldowns[0] > time.time() + 3500.0
    assert prov.is_pool_available() is True

    # If remaining key also hits 401, whole provider pool reports unavailable immediately
    good_client.chat.completions.create.side_effect = Exception("Error code: 401 - unauthorized")
    with patch("engine.telemetry.record_event"):
        with pytest.raises(Exception, match="401"):
            prov._call_round([{"role": "user", "content": "hi"}], tools=None)
    assert prov.is_pool_available() is False


def test_openai_provider_stream_quarantines_401_key():
    """Streaming round must also quarantine 401 keys across the pool without retrying dead keys."""
    bad_client_1 = MagicMock()
    bad_client_1.chat.completions.create.side_effect = Exception(
        "error code: 401 - invalid api key"
    )
    bad_client_2 = MagicMock()
    bad_client_2.chat.completions.create.side_effect = Exception("401 invalid_api_key")

    prov = _make_test_openai_provider([bad_client_1, bad_client_2])

    with patch("engine.telemetry.record_event"):
        with pytest.raises(Exception, match="401"):
            prov._stream_round([{"role": "user", "content": "hi"}], tools=None)

    assert bad_client_1.chat.completions.create.call_count == 1
    assert bad_client_2.chat.completions.create.call_count == 1
    assert prov.is_pool_available() is False


def test_debit_spread_rejects_inverted_short_wing_and_uses_coherent_bs_or_wider_strike():
    """Inverted OTM short quote (>= buy_prem) must not create zero-loss/rr=0.00 spread."""
    from engine.defined_risk_spreads import build_defined_risk_spread

    # Inverted illiquid short PE quote (60.0 >= long ATM PE 45.0)
    inverted_chain = [
        SimpleNamespace(
            symbol="NFO:GODFRYPHLP26DEC4900PE",
            option_type="PE",
            strike=4900.0,
            last_price=60.0,
            expiry="2026-12-31",
        ),
        SimpleNamespace(
            symbol="NFO:GODFRYPHLP26DEC4850PE",
            option_type="PE",
            strike=4850.0,
            last_price=22.0,
            expiry="2026-12-31",
        ),
    ]
    with patch("market.options.get_options_chain", return_value=inverted_chain):
        spread = build_defined_risk_spread(
            underlying="GODFRYPHLP",
            spot_price=5000.0,
            strategy="BEAR_PUT_SPREAD",
            dte=14,
            lot_size=100,
            primary_strike=5000.0,
            primary_premium=45.0,
            expiry_date="2026-12-31",
        )
    assert spread.net_debit_or_credit > 0
    assert spread.max_loss > 0
    assert spread.max_profit > 0
    assert spread.risk_reward_ratio > 0


def test_record_alert_does_not_leak_equity_entry_price_into_spread_primary_premium():
    """Spot/futures alerts without strike/option_premium must not pass entry_price (spot) as option premium."""
    from engine.alert_scrutiny import alert_scrutiny_auditor
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine
    from engine.learning_engine import pattern_learning_engine

    pattern_learning_engine.clear_symbol_lockout("WIPRO")
    engine = AutoAlertEngine()

    def _it_alert(aid: str, sym: str, price: float) -> AutoAlert:
        return AutoAlert(
            alert_id=aid,
            alert_type="INTRADAY_BREAKOUT_SPARK",
            stage="IGNITED",
            symbol=sym,
            exchange="NSE",
            direction="BULLISH",
            headline=f"{sym} Long",
            summary="Sector cluster seed",
            trigger_level=price,
            target_level=round(price * 1.05, 2),
            stop_loss=round(price * 0.98, 2),
            ltp=price,
            confidence=85,
            metrics={"sector_id": "it"},
            is_live=True,
            environment="LIVE",
        )

    engine._alerts = [_it_alert("it-seed-1", "INFY", 1800.0), _it_alert("it-seed-2", "TCS", 4200.0)]

    alert = AutoAlert(
        alert_id="it-wipro-spot-20261130",
        alert_type="BREAKOUT_RETEST",
        stage="IGNITED",
        symbol="WIPRO",
        exchange="NSE",
        direction="BULLISH",
        headline="WIPRO Breakout Retest",
        summary="Test breakout retest alert on underlying equity",
        trigger_level=550.0,
        target_level=590.0,
        stop_loss=535.0,
        ltp=552.0,
        confidence=85,
        underlying_spot=552.0,
        strike=None,
        option_premium=None,
        actionable_plan={"recommended_entry": "550.0", "stop_loss": "535.0"},
        metrics={"sector_id": "it", "spot": 552.0, "rvol": 2.1},
        is_live=True,
        environment="LIVE",
    )

    from engine.defined_risk_spreads import build_defined_risk_spread as _orig_build_spread

    captured_calls: list[dict] = []

    def _capture_spread(**kwargs):
        captured_calls.append(kwargs)
        return _orig_build_spread(**kwargs)

    mock_scrutiny = SimpleNamespace(
        status="PASSED",
        score=85,
        trap_risk_warning=None,
        rejection_reason=None,
        to_dict=lambda: {"status": "PASSED", "score": 85},
    )
    mock_q_verdict = SimpleNamespace(
        is_vetoed=False,
        conviction_tier="DEFINED_RISK",
        execution_mandate="HEDGED_SPREAD_MANDATORY",
        veto_reason=None,
        to_dict=lambda: {
            "execution_mandate": "HEDGED_SPREAD_MANDATORY",
            "conviction_tier": "DEFINED_RISK",
        },
    )

    with (
        patch.object(engine, "_save", return_value=None),
        patch.object(alert_scrutiny_auditor, "scrutinize_alert", return_value=mock_scrutiny),
        patch(
            "engine.quality_gate.evaluate_institutional_quality_gate",
            return_value=mock_q_verdict,
        ),
        patch("market.options.get_options_chain", return_value=[]),
        patch("engine.defined_risk_spreads.build_defined_risk_spread", side_effect=_capture_spread),
    ):
        recorded = engine.record_alert(alert)

    assert recorded is True
    assert len(captured_calls) == 1
    assert captured_calls[0]["primary_strike"] is None
    assert captured_calls[0]["primary_premium"] is None
    assert "hedged_spread" in alert.metrics
    assert alert.metrics["hedged_spread"]["max_profit"] > 0
    assert alert.metrics["hedged_spread"]["risk_reward_ratio"] >= 0.25


def test_scan_equity_nfo_sets_pool_deadline_and_dryup_respects_budget():
    """Outer scan_equity_nfo_now worker wrapper must bind _pool_tls.deadline so _pool_has_budget cooperates."""
    from engine.auto_alert_engine import AutoAlertEngine

    engine = AutoAlertEngine(max_buffer=10)
    observed_deadlines: list[float | None] = []

    def _spy_detector(*args, **kwargs):
        observed_deadlines.append(getattr(engine._pool_tls, "deadline", None))
        assert engine._pool_has_budget(1.0) is True
        return []

    with (
        patch.dict(os.environ, {"CHANAKYA_TESTING": "1"}),
        patch.object(engine, "_get_cycle_quotes", return_value={}),
        patch.object(engine, "scan_index_micro_scalp", side_effect=_spy_detector),
        patch.object(engine, "scan_0dte_gamma_unpin", return_value=[]),
        patch.object(engine, "scan_smt_sweeps", return_value=[]),
        patch.object(engine, "scan_index_call_setups", return_value=[]),
        patch.object(engine, "scan_index_put_setups", return_value=[]),
        patch.object(engine, "scan_opening_drives", return_value=[]),
        patch.object(engine, "scan_index_contagion", return_value=[]),
        patch.object(engine, "scan_thematic_peer_sympathy", return_value=[]),
        patch.object(engine, "scan_circuits", return_value=[]),
        patch.object(engine, "scan_afternoon_thrusts", return_value=[]),
        patch.object(engine, "scan_order_book_thrusts", return_value=[]),
        patch.object(engine, "_should_run_detector", return_value=False),
    ):
        engine.scan_equity_nfo_now()

    assert len(observed_deadlines) == 1
    assert observed_deadlines[0] is not None
    assert observed_deadlines[0] > time.monotonic()

    # Verify _run_detector_singleflight skips execution immediately if budget already exhausted
    engine._pool_tls.deadline = time.monotonic() - 1.0
    try:
        called = []
        assert engine._run_detector_singleflight("test_det", lambda: called.append(1) or []) == []
        assert called == []
    finally:
        engine._pool_tls.deadline = None


def test_anchored_vwap_emits_no_sqrt_runtime_warning():
    """compute_anchored_vwap must not emit RuntimeWarning: invalid value encountered in sqrt."""
    from analysis.anchored_vwap import compute_anchored_vwap

    idx = pd.date_range("2026-11-30 09:15", periods=25, freq="5min")
    df = pd.DataFrame(
        {
            "open": np.full(25, 100.0),
            "high": np.full(25, 100.0),
            "low": np.full(25, 100.0),
            "close": np.full(25, 100.0),
            "volume": [0.0] * 5 + [1000.0] * 20,
        },
        index=idx,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = compute_anchored_vwap(df, anchor_index=0)
    sqrt_warns = [w for w in caught if "invalid value encountered in sqrt" in str(w.message)]
    assert sqrt_warns == []
    assert res is not None
    assert res.current_avwap == 100.0


def test_openai_provider_fails_over_on_reasoning_token_exhaustion():
    """If reasoning model spends all max_tokens on thinking (empty content at finish_reason=length), fail over cleanly."""
    client = MagicMock()
    exhausted_msg = SimpleNamespace(content="", tool_calls=None)
    exhausted_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=exhausted_msg, finish_reason="length")]
    )
    valid_msg = SimpleNamespace(content='{"verdict": "PASS"}', tool_calls=None)
    valid_resp = SimpleNamespace(choices=[SimpleNamespace(message=valid_msg, finish_reason="stop")])
    client.chat.completions.create.side_effect = [exhausted_resp, valid_resp]

    prov = _make_test_openai_provider([client])
    prov.model = "nvidia/nemotron-3.5-lightning-30b-a3b,nvidia/nemotron-3.5-bolt-e4b"

    text, tcs = prov._call_round([{"role": "user", "content": "hi"}], tools=None, max_tokens=350)
    assert text == '{"verdict": "PASS"}'
    assert tcs == []
    assert client.chat.completions.create.call_count == 2


def test_groq_model_cascade_prioritizes_speed_reasoning_and_tool_calling():
    """Default Groq provider build places openai/gpt-oss-120b ahead of fallbacks cleanly."""
    from agent.core import _build_custom_openai_provider

    with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test_1,gsk_test_2"}, clear=False):
        os.environ.pop("GROQ_MODEL", None)
        prov = _build_custom_openai_provider("groq", None, MagicMock(), "sys")
    assert prov is not None
    models = [m.strip() for m in prov.model.split(",")]
    assert models == ["qwen/qwen3.8-27b", "openai/gpt-oss-20b", "openai/gpt-oss-120b"]


def test_cascading_provider_fails_over_on_inline_gemini_error_string():
    """CascadingLLMProvider must fail over when GeminiProvider returns inline error sentinel strings."""
    from agent.core import CascadingLLMProvider

    gem_mock = MagicMock()
    gem_mock.model = "gemini-3-flash-preview"
    gem_mock._base_url = None
    gem_mock.provider_name = "Google Gemini / gemini-3-flash-preview"
    gem_mock.is_pool_available.return_value = True
    gem_mock.chat.return_value = "[Gemini error: 503 Service Unavailable]"

    groq_mock = MagicMock()
    groq_mock.model = "openai/gpt-oss-120b"
    groq_mock._base_url = "https://api.groq.com/openai/v1"
    groq_mock.provider_name = "api.groq.com / openai/gpt-oss-120b"
    groq_mock.is_pool_available.return_value = True
    groq_mock.chat.return_value = "Recovered via Groq"

    cascade = CascadingLLMProvider([gem_mock, groq_mock])
    with patch("engine.telemetry.record_event"):
        res = cascade.chat([{"role": "user", "content": "hi"}], stream=False)
    assert res == "Recovered via Groq"
    assert gem_mock.chat.call_count == 1
    assert groq_mock.chat.call_count == 1


def test_cascading_provider_deduplicates_nested_providers():
    """Flattening nested CascadingLLMProvider eliminates duplicate provider entries."""
    from agent.core import CascadingLLMProvider, OpenAIProvider

    p1 = OpenAIProvider.__new__(OpenAIProvider)
    p1._base_url = "https://api.groq.com/openai/v1"
    p1.model = "openai/gpt-oss-120b"
    p1.registry = MagicMock()
    p1.system_prompt = "sys"

    p2 = OpenAIProvider.__new__(OpenAIProvider)
    p2._base_url = "https://integrate.api.nvidia.com/v1"
    p2.model = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    p2.registry = MagicMock()
    p2.system_prompt = "sys"

    p2_dup = OpenAIProvider.__new__(OpenAIProvider)
    p2_dup._base_url = "https://integrate.api.nvidia.com/v1"
    p2_dup.model = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    p2_dup.registry = MagicMock()
    p2_dup.system_prompt = "sys"

    inner = CascadingLLMProvider([p2_dup, p1])
    outer = CascadingLLMProvider([p1, p2, inner])
    assert len(outer.providers) == 2


def test_gemini_thinking_budget_applied_per_candidate_model_with_lite_fallback():
    """Having a -lite model in comma-separated list must NOT disable thinking_budget on primary non-lite model."""
    from google.genai import types as genai_types
    from agent.core import GeminiProvider

    prov = GeminiProvider.__new__(GeminiProvider)
    prov.model = "gemini-3-flash-preview,gemini-3.5-flash-lite"
    prov.registry = MagicMock()
    prov.system_prompt = "sys"
    prov.supports_tools = False
    prov.default_max_tokens = 1200
    prov._genai_types = genai_types
    prov._clients = [MagicMock()]
    prov._get_active_client = lambda: (0, prov._clients[0])
    prov._pace_request = lambda: None
    prov._current_idx = 0
    prov._lock = threading.Lock()
    prov._get_client = lambda: prov._clients[0]

    chat_sess = MagicMock()
    resp_mock = MagicMock()
    resp_mock.text = '{"verdict":"PASS"}'
    resp_mock.candidates = []
    chat_sess.send_message.return_value = resp_mock
    prov._clients[0].chats.create.return_value = chat_sess

    prov.chat(
        messages=[{"role": "user", "content": "audit"}],
        stream=False,
        enable_tools=False,
        thinking_budget=0,
    )
    cfg = prov._clients[0].chats.create.call_args.kwargs["config"]
    assert cfg.thinking_config is not None
    tl = getattr(cfg.thinking_config, "thinking_level", None)
    assert cfg.thinking_config.thinking_budget == 0 or (
        tl is not None and "MINIMAL" in str(tl).upper()
    )


def test_openai_stream_fails_over_on_reasoning_token_exhaustion():
    """Streaming path must also fail over if finish_reason=='length' leaves content empty."""
    prov = _make_test_openai_provider([MagicMock()])
    prov.model = "nvidia/nemotron-3.5-lightning-30b-a3b,nvidia/nemotron-3.5-bolt-e4b"

    chunk_exhausted = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="length", delta=SimpleNamespace(content=None, tool_calls=None)
            )
        ]
    )
    chunk_valid = SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop", delta=SimpleNamespace(content="OK", tool_calls=None)
            )
        ]
    )
    prov._clients[0].chat.completions.create.side_effect = [[chunk_exhausted], [chunk_valid]]

    text, tcs = prov._stream_round([{"role": "user", "content": "hi"}], tools=None, max_tokens=350)
    assert text == "OK"
    assert tcs == []
    assert prov._clients[0].chat.completions.create.call_count == 2


def test_web_settings_exposes_all_modern_ai_provider_keys():
    """Web settings allowlist must expose Groq, NVIDIA, OpenRouter, Cerebras, SambaNova & Deep model routing."""
    from web.skills import _SETTINGS_ALLOWED_WRITE

    for expected_key in (
        "AI_DEEP_PROVIDER",
        "AI_DEEP_MODEL",
        "GEMINI_MODEL",
        "GEMINI_FAST_MODEL",
        "GROQ_API_KEY",
        "GROQ_MODEL",
        "NVIDIA_API_KEY",
        "NVIDIA_MODEL",
        "OPENROUTER_API_KEY",
        "OPENROUTER_MODEL",
        "CEREBRAS_API_KEY",
        "SAMBANOVA_API_KEY",
    ):
        assert expected_key in _SETTINGS_ALLOWED_WRITE


def test_fyers_rate_gate_aborts_immediately_on_expired_thread_deadline():
    """Timed-out scanner workers must exit FyersRateGate immediately instead of blocking 30s."""
    from market.fyers_rate_gate import (
        FyersCallCategory,
        UnifiedFyersRateGate,
        get_thread_rate_deadline,
        set_thread_rate_deadline,
    )

    gate = UnifiedFyersRateGate(plan="PRIME", max_per_sec=1.0, max_per_min=10.0)
    gate.reset_state()
    prev = set_thread_rate_deadline(time.monotonic() - 0.5)
    t0 = time.monotonic()
    try:
        ok_hist = gate.acquire(FyersCallCategory.HISTORICAL)
        ok_depth = gate.acquire(FyersCallCategory.DEPTH_CHAIN)
        # Execution ORDER bucket must never be suppressed by scanner deadline
        ok_order = gate.acquire(FyersCallCategory.ORDER)
    finally:
        set_thread_rate_deadline(prev)

    assert ok_hist is False
    assert ok_depth is False
    assert ok_order is True
    assert (time.monotonic() - t0) < 0.25
    assert get_thread_rate_deadline() == prev


def test_llm_deadline_clamps_openai_http_timeout():
    """OpenAIProvider._call_round inside run_with_deadline(5.0) must clamp HTTP timeout <= 5.0s."""
    from engine.llm_deadline import (
        get_llm_thread_remaining,
        reset_deadline_slots,
        run_with_deadline,
    )

    reset_deadline_slots()
    client = MagicMock()
    good_msg = SimpleNamespace(content="OK", tool_calls=None)
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=good_msg, finish_reason="stop")]
    )
    prov = _make_test_openai_provider([client])

    def _work():
        rem = get_llm_thread_remaining()
        assert rem is not None and 0 < rem <= 5.0
        return prov._call_round([{"role": "user", "content": "hi"}], tools=None)

    text, tcs = run_with_deadline(_work, timeout=5.0, label="test-clamp")
    assert text == "OK"
    assert tcs == []
    used_timeout = client.chat.completions.create.call_args.kwargs["timeout"]
    assert 1.5 <= used_timeout <= 5.0


def test_map_nonblocking_propagates_outer_deadline_and_rate_budget():
    """_map_nonblocking must clamp timeout against outer _pool_tls.deadline and set rate deadline."""
    from engine.auto_alert_engine import AutoAlertEngine
    from market.fyers_rate_gate import get_thread_rate_deadline

    engine = AutoAlertEngine(max_buffer=5)
    seen = []

    def _item_fn(x):
        seen.append((x, getattr(engine._pool_tls, "deadline", None), get_thread_rate_deadline()))
        return x

    engine._pool_tls.deadline = time.monotonic() + 3.0
    try:
        out = engine._map_nonblocking(
            [1, 2], _item_fn, max_workers=2, timeout_sec=15.0, label="test"
        )
    finally:
        engine._pool_tls.deadline = None

    assert sorted(out) == [1, 2]
    assert len(seen) == 2
    for _, tls_dl, rate_dl in seen:
        assert tls_dl is not None
        assert rate_dl is not None
        assert (tls_dl - time.monotonic()) <= 3.0


def test_scrutinize_alert_zero_timeout_runs_tier1_without_llm_call():
    """timeout=0.0 must still enforce Tier-1 gates and skip Step 2 LLM without erroring."""
    from engine.alert_scrutiny import AlertScrutinyAuditor

    auditor = AlertScrutinyAuditor()
    alert = SimpleNamespace(
        alert_id="test-zero-to-1",
        alert_type="BREAKOUT_RETEST",
        symbol="NIFTY",
        exchange="NSE",
        direction="BULLISH",
        stage="IGNITED",
        ltp=24000.0,
        stop_loss=23800.0,
        target_level=24600.0,
        confidence=78,
        metrics={"rvol": 2.0, "segment": "FNO_INDEX"},
        actionable_plan={"action": "BUY"},
        is_live=False,
        environment="TEST",
    )
    with patch.object(auditor, "_execute_fast_llm_scrutiny") as llm_spy:
        res = auditor.scrutinize_alert(alert, timeout=0.0)
    llm_spy.assert_not_called()
    assert res.status in ("APPROVED", "QUANT_VERIFIED", "REJECTED")


def test_fyers_rest_patch_guards_non_json_403_and_prevents_json_decode_error():
    """Harden FyersModel.service so HTML 403 / empty 502 responses never raise JSONDecodeError or share error_resp."""
    import requests
    from brokers.fyers import _patch_fyers_rest_service

    class _FakeService:
        def __init__(self):
            self.session = requests.Session()
            self.error_resp = {"s": "error", "code": 0, "message": "Bad request"}

        def post_call(self, api, header, data=None, data_flag=False):
            return self.error_resp

    class _FakeFyers:
        def __init__(self):
            self.service = _FakeService()

    sdk = _FakeFyers()
    _patch_fyers_rest_service(sdk)

    assert sdk.service.session.headers.get("Accept") == "application/json"

    resp = requests.Response()
    resp.status_code = 403
    resp.headers["Content-Type"] = "text/html; charset=UTF-8"
    resp._content = b"<!DOCTYPE html><html><body>Cloudflare 403</body></html>"
    for hook in sdk.service.session.hooks["response"]:
        resp = hook(resp)

    parsed = resp.json()
    assert parsed["s"] == "error"
    assert parsed["code"] == 403
    assert "non-json response" in parsed["message"].lower()

    # Empty 502 response must also degrade cleanly without JSONDecodeError
    resp_empty = requests.Response()
    resp_empty.status_code = 502
    resp_empty._content = b""
    for hook in sdk.service.session.hooks["response"]:
        resp_empty = hook(resp_empty)
    parsed_empty = resp_empty.json()
    assert parsed_empty["code"] == 502

    # Shared error_resp template must be copied per call
    res_a = sdk.service.post_call("/quotes", "hdr")
    res_b = sdk.service.post_call("/quotes", "hdr")
    assert res_a is not res_b
    assert res_a is not sdk.service.error_resp


def test_fyers_global_quotes_v2_latch_shared_across_real_sdk_instances(monkeypatch):
    """Real SDK quotes_v2 403 must latch process-wide across FyersAPI instances and thread concurrency."""
    import brokers.fyers as bf

    prev_global = bf._GLOBAL_QUOTES_V2_BLOCKED_UNTIL
    bf._GLOBAL_QUOTES_V2_BLOCKED_UNTIL = 0.0
    v2_calls = 0
    get_calls = 0

    class _FakeRealFyersModel:
        __module__ = "fyers_apiv3.fyersModel"

        def quotes_v2(self, payload):
            nonlocal v2_calls
            v2_calls += 1
            return {"s": "error", "code": 403, "message": "HTTP 403 non-JSON response (text/html)"}

        def quotes(self, payload):
            nonlocal get_calls
            get_calls += 1
            return {
                "s": "ok",
                "d": [{"n": "NSE:SBIN-EQ", "s": "ok", "v": {"lp": 820.5}}],
            }

    monkeypatch.setattr("brokers.fyers._fyers_rate_limiter.acquire", lambda **kw: True)
    try:
        api1 = bf.FyersAPI(app_id="TEST-100", secret_key="secret")
        api1._access_token = "tok1"
        monkeypatch.setattr(api1, "_get_fyers", lambda: _FakeRealFyersModel())

        q1 = api1.get_quote(["NSE:SBIN-EQ"])
        assert q1["NSE:SBIN-EQ"].last_price == 820.5
        assert v2_calls == 1
        assert get_calls == 1
        assert api1._quotes_v2_blocked is True

        # Second independent FyersAPI instance must immediately skip blocked quotes_v2
        api2 = bf.FyersAPI(app_id="TEST-100", secret_key="secret")
        api2._access_token = "tok1"
        monkeypatch.setattr(api2, "_get_fyers", lambda: _FakeRealFyersModel())
        q2 = api2.get_quote(["NSE:SBIN-EQ"])
        assert q2["NSE:SBIN-EQ"].last_price == 820.5
        assert v2_calls == 1
        assert get_calls == 2
    finally:
        bf._GLOBAL_QUOTES_V2_BLOCKED_UNTIL = prev_global


def test_fyers_rate_gate_denied_logs_debug_when_deadline_expired(caplog):
    """Intentional rate-gate abort on expired thread scan deadline must log at DEBUG, not WARNING."""
    import logging
    from brokers.fyers import _log_rate_gate_denied
    from market.fyers_rate_gate import set_thread_rate_deadline

    prev = set_thread_rate_deadline(time.monotonic() - 1.0)
    try:
        with caplog.at_level(logging.DEBUG, logger="brokers.fyers"):
            caplog.clear()
            _log_rate_gate_denied("expiries (NSE:INDIGO-EQ)", default_level=logging.WARNING)
            assert not any(r.levelno >= logging.WARNING for r in caplog.records)
            assert any(r.levelno == logging.DEBUG for r in caplog.records)
    finally:
        set_thread_rate_deadline(prev)

    with caplog.at_level(logging.DEBUG, logger="brokers.fyers"):
        caplog.clear()
        _log_rate_gate_denied("positions query", default_level=logging.WARNING)
        assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_index_high_premium_option_resolver_preserves_viable_rr_for_sensex_and_midcp(monkeypatch):
    """High-premium SENSEX/BANKNIFTY (>=350) and MIDCPNIFTY (>=150) option targets must preserve >=1.8R."""
    from types import SimpleNamespace
    from engine.option_resolver import resolve_option_contract

    def _mock_chain(sym, **kw):
        if sym == "SENSEX":
            return [
                SimpleNamespace(
                    symbol="BSE:SENSEX26D0384100CE",
                    option_type="CE",
                    strike=84100.0,
                    ltp=619.65,
                    last_price=619.65,
                    bid=618.0,
                    ask=620.5,
                    oi=150000,
                    volume=50000,
                    delta=0.52,
                    iv=15.5,
                    expiry="2026-12-03",
                    lot_size=20,
                )
            ]
        return [
            SimpleNamespace(
                symbol="NSE:MIDCPNIFTY26DEC14475PE",
                option_type="PE",
                strike=14475.0,
                ltp=278.2,
                last_price=278.2,
                bid=277.6,
                ask=279.2,
                oi=50000,
                volume=40000,
                delta=-0.45,
                iv=19.3,
                expiry="2026-12-29",
                lot_size=120,
            )
        ]

    monkeypatch.setattr("market.options.get_options_chain", _mock_chain)

    sensex_plan = resolve_option_contract(
        "SENSEX",
        direction="BULLISH",
        spot=84030.06,
        underlying_sl=83124.20,
        underlying_target=85841.21,
        india_vix=15.8,
        require_listed_contract=False,
    )
    assert sensex_plan is not None
    s_risk = sensex_plan.entry_premium - sensex_plan.sl_premium
    s_reward = sensex_plan.t1_premium - sensex_plan.entry_premium
    assert (s_reward / s_risk) >= 1.8

    midcp_plan = resolve_option_contract(
        "MIDCPNIFTY",
        direction="BEARISH",
        spot=14471.85,
        underlying_sl=14531.80,
        underlying_target=14356.10,
        india_vix=15.8,
        require_listed_contract=False,
    )
    assert midcp_plan is not None
    m_risk = midcp_plan.entry_premium - midcp_plan.sl_premium
    m_reward = midcp_plan.t1_premium - midcp_plan.entry_premium
    assert m_risk >= 25.0  # Delta-calibrated risk (~26.98), not strangled to hardcoded ₹18
    assert (m_reward / m_risk) >= 1.8


def test_tbt_top2_promotion_and_nifty_fut_small_lots_do_not_trigger_false_spoof():
    """Level-3 NIFTY26DECFUT bid promotion into top-2 or sub-100-lot flicker must not falsely flag BID_SPOOF."""
    from market.fyers_tbt_manager import FyersTbtManager

    class _Proto:
        def __init__(self, b_px, b_qty, a_px, a_qty, ltp):
            self.ltp = ltp
            self.last_price = ltp
            self.tbq = sum(b_qty)
            self.tsq = sum(a_qty)
            self.bid_prices = b_px
            self.bid_qtys = b_qty
            self.bid_orders = [2] * len(b_px)
            self.ask_prices = a_px
            self.ask_qtys = a_qty
            self.ask_orders = [2] * len(a_px)
            self.timestamp = time.time()

    mgr = FyersTbtManager()
    sym = "NSE:NIFTY26DECFUT"
    # Tick 1: 31-lot (2,015 qty) resting bid at level 3 (25943.5)
    mgr._handle_depth_update(
        sym,
        _Proto(
            [25945.0, 25944.0, 25943.5],
            [400, 400, 2015],
            [25946.0, 25947.0, 25948.0],
            [500, 500, 500],
            25945.5,
        ),
    )
    res1 = mgr.get_50_depth(sym)
    assert res1["fleeing_bid_wall_detected"] is False

    # Tick 2: Level-3 bid steps up / disappears (should not false-trigger NIFTY spoof veto)
    mgr._handle_depth_update(
        sym,
        _Proto(
            [25945.5, 25944.5, 25942.0],
            [2015, 400, 400],
            [25946.5, 25947.5, 25948.5],
            [500, 500, 500],
            25946.0,
        ),
    )
    res2 = mgr.get_50_depth(sym)
    assert res2["fleeing_bid_wall_detected"] is False


def test_index_stream_quote_recovers_missing_change_pct_from_daily_levels_pdc(monkeypatch):
    """When WS index tick omits prev_close/change_pct (0.0), _ws_quotes must recover change_pct from PDC."""
    from types import SimpleNamespace
    from market.quotes import _ws_quotes

    fake_tick = SimpleNamespace(
        symbol="NSE:NIFTY BANK",
        ltp=63870.25,
        open=0.0,
        high=0.0,
        low=0.0,
        close=0.0,
        volume=0,
        change=0.0,
        change_pct=0.0,
        timestamp=time.time(),
        bid=0.0,
        ask=0.0,
        atp=0.0,
    )
    fake_ws = SimpleNamespace(connected=True, get_tick=lambda *a, **kw: fake_tick)

    monkeypatch.setattr("market.quotes.get_data_broker_key", lambda: "fyers")
    monkeypatch.setattr("market.websocket.ws_manager", fake_ws)
    monkeypatch.setattr("market.calendar.is_market_open", lambda *a, **kw: True)
    monkeypatch.setattr(
        "engine.daily_levels.daily_levels_store.get_levels",
        lambda *a, **kw: SimpleNamespace(pdc=63500.0),
    )

    out = _ws_quotes(["BANKNIFTY"], correlation_id="test-cid")
    assert "BANKNIFTY" in out
    assert out["BANKNIFTY"].change_pct == round((63870.25 - 63500.0) / 63500.0 * 100.0, 2)


def test_untriggered_primed_watch_cannot_supersede_active_ignited_opposing_trade(
    tmp_path, monkeypatch
):
    """An un-triggered PRIMED breakdown watch must never kill an already-IGNITED active opposing trade."""
    from datetime import datetime, timedelta
    from config.constants import IST
    from engine.auto_alert_engine import AutoAlert, AutoAlertEngine

    monkeypatch.setenv("CHANAKYA_TESTING", "0")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(
        "engine.auto_alert_engine.AutoAlertEngine._save", lambda self, *a, **kw: None
    )

    eng = AutoAlertEngine()
    eng._alerts_file = tmp_path / "auto_alerts.json"
    eng._alerts = []

    now_dt = datetime.now(IST)
    active_exp = (now_dt + timedelta(days=27)).strftime("%Y-%m-%d")
    active_ce = AutoAlert(
        alert_id="aa-smt-sweep-midcpnifty-ce-20261130",
        alert_type="SMT_SWEEP",
        stage="IGNITED",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        headline="SMT SWEEP CE",
        summary="Bullish SMT sweep triggered",
        ltp=356.0,
        trigger_level=359.5,
        stop_loss=293.4,
        target_level=486.5,
        strike=14475.0,
        option_type="CE",
        expiry_date=active_exp,
        contract_symbol="NSE:MIDCPNIFTY26DEC14475CE",
        confidence=84,
        created_at=(now_dt - timedelta(minutes=12)).strftime("%Y-%m-%d %H:%M:%S IST"),
        is_live=True,
        environment="LIVE",
    )
    eng._alerts.append(active_ce)

    primed_pe_watch = AutoAlert(
        alert_id="aa-index-put-setup-midcpnifty-pe-14475-0915-20261130",
        alert_type="INDEX_PUT_SETUP",
        stage="PRIMED",
        symbol="MIDCPNIFTY",
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        headline="DAY LOW BREAKDOWN WATCH: MIDCPNIFTY 14475 PE",
        summary="Approaching session low",
        ltp=278.2,
        trigger_level=278.2,
        stop_loss=238.2,
        target_level=358.2,
        strike=14475.0,
        option_type="PE",
        expiry_date=active_exp,
        contract_symbol="NSE:MIDCPNIFTY26DEC14475PE",
        confidence=92,
        actionable_plan={"is_watch_only": True},
        metrics={"choch": True, "spot": 14471.9, "vwap": 14473.6, "rvol": 1.8},
        created_at=now_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        is_live=True,
        environment="LIVE",
    )

    recorded = eng.record_alert(primed_pe_watch)
    assert recorded is False
    assert active_ce.is_active is True
    assert active_ce.is_invalidated is False
    assert active_ce.stage == "IGNITED"


def test_adversarial_trap_short_squeeze_unwind_near_pdh_not_hard_vetoed(monkeypatch):
    """SHORT_SQUEEZE_UNWIND near PDH must warn rather than hard-veto as RESISTANCE_COLLISION."""
    from types import SimpleNamespace
    from engine.alert_scrutiny import AlertScrutinyAuditor

    auditor = AlertScrutinyAuditor()
    alert = SimpleNamespace(
        alert_id="aa-index-call-setup-sensex-20261130",
        alert_type="INDEX_CALL_SETUP",
        symbol="SENSEX",
        exchange="BFO",
        segment="FNO_INDEX",
        direction="BULLISH",
        stage="IGNITED",
        ltp=650.0,
        trigger_level=650.0,
        stop_loss=530.0,
        target_level=900.0,
        underlying_spot=84253.0,
        structural_spot_sl=84125.0,
        confidence=92,
        metrics={
            "spot": 84253.0,
            "vwap": 84120.0,
            "rvol": 1.95,
            "segment": "FNO_INDEX",
            "signals": ["SHORT_SQUEEZE_UNWIND"],
        },
        actionable_plan={"action": "BUY CE"},
        is_live=False,
        environment="TEST",
    )

    monkeypatch.setattr(
        "engine.daily_levels.daily_levels_store.get_levels",
        lambda *a, **kw: SimpleNamespace(
            pdh=84286.1, pdl=83200.0, pdc=83840.0, cpr={}, camarilla={}
        ),
    )
    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor._execute_fast_llm_scrutiny",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "market.fyers_tbt_manager.fyers_tbt_manager.get_50_depth",
        lambda *a, **kw: {"status": "UNAVAILABLE"},
    )

    res = auditor.scrutinize_alert(alert, timeout=0.0)
    assert res.status in ("APPROVED", "QUANT_VERIFIED"), (
        f"Unexpected rejection: {res.rejection_reason}"
    )
    assert "Adversarial Trap Invalidator Veto" not in (res.rejection_reason or "")


def test_telegram_template_primed_proximity_clean_signals_and_entry():
    """
    Reproduces MIDCPNIFTY 14475 PE [STAGE PRIMED] alert contradictions:
    - VSA_UNAVAILABLE must never print 'Vsa Unavailable'
    - AI excerpt must not cut off mid-sentence into an orphan trailing word like '. Breakout'
    - SPOT_BREAKDOWN_WATCH + SL-LIMIT trigger must not emit contradictory 'LIMIT order in OTE' advice
    """
    from bot.alert_templates import format_auto_alert_telegram
    from engine.alert_model import AutoAlert

    alert = AutoAlert(
        alert_id="aa-index-put-setup-midcpnifty-20261130",
        alert_type="INDEX_PUT_SETUP",
        symbol="MIDCPNIFTY 14475 PE",
        underlying_spot=14471.85,
        exchange="NFO",
        segment="FNO_INDEX",
        direction="BEARISH",
        stage="PRIMED",
        ltp=278.2,
        trigger_level=278.2,
        stop_loss=260.2,
        target_level=314.2,
        confidence=92,
        headline="[PRIMED PROXIMITY] DAY LOW BREAKDOWN WATCH: MIDCPNIFTY 14475 PE (Lot: 120)",
        summary="Pre-Breakdown Proximity Watch: Spot (₹14,471.9) approaching Session Low (₹14,443.6). Entry Trigger: Spot ₹14,443.6 (Opt CMP ₹278.2 -> Est. Trigger Prem ~₹291.5)",
        actionable_plan={
            "action": "WATCH MIDCPNIFTY 14475 PE",
            "entry_zone": "₹267.1 – ₹282.4",
            "entry_type": "SPOT_BREAKDOWN_WATCH",
            "sl_limit_trigger": "₹285.2",
            "sl_limit_price": "₹289.5",
            "stop_loss": "₹260.2",
            "t1": "₹314.2",
            "t2": "₹335.8",
            "t3": "₹368.2",
            "no_chase_above": "₹287.9",
            "rr": "1:2.0",
            "style": "CONTINUATION",
            "is_watch_only": True,
        },
        metrics={
            "vsa_signal": "VSA_UNAVAILABLE",
            "signals": ["DAY_HIGH_SUPPLY_REJECTION", "DAY_LOW_PROXIMITY"],
            "llm_logic_confirmation": (
                "⚡ CHOP REGIME CONVERGENCE: ADR Exhaustion (126.6% consumed of 60.5 pts) "
                "on AVERAGE CPR (0.13%). Breakout chasing at extremes vetoed; fade only."
            ),
            "cpr": {
                "pivot": 14389.3,
                "bc": 14380.0,
                "tc": 14398.6,
                "width_pct": 0.13,
                "cpr_type": "AVERAGE",
                "is_narrow": False,
                "is_wide": False,
            },
            "cpr_type": "AVERAGE",
        },
        is_live=True,
        environment="LIVE",
    )

    msg = format_auto_alert_telegram(alert)
    assert "Vsa Unavailable" not in msg
    assert "VSA_UNAVAILABLE" not in msg
    assert "LIMIT order in OTE" not in msg
    assert "On Trigger Breach" in msg
    assert "285.2" in msg
    assert "Opt CMP" in msg
    assert not msg.rstrip().endswith(". Breakout")
    assert ". Breakout<" not in msg


def test_cpr_classification_consistent_between_daily_levels_and_regime_sentinel():
    """
    Both daily_levels and session_regime_sentinel must use SSOT calibrated CPR thresholds
    so 0.13% MIDCPNIFTY CPR is never reported as NARROW on one line and AVERAGE on another.
    """
    from engine.daily_levels import compute_daily_levels_from_prices
    from engine.session_regime_sentinel import calculate_cpr

    # Width ~0.127% (~0.13% rounded), above MIDCPNIFTY p25 narrow threshold (0.10%)
    dl = compute_daily_levels_from_prices("MIDCPNIFTY", pdh=14445.0, pdl=14350.0, pdc=14370.0)
    cpr_reg = calculate_cpr(
        high=14445.0, low=14350.0, close=14370.0, is_index=True, symbol="MIDCPNIFTY"
    )

    assert cpr_reg.cpr_type == "AVERAGE"
    assert dl.cpr["is_narrow"] is False
    assert dl.cpr["cpr_type"] != "NARROW"


def test_index_put_setup_dte_scaled_spread_and_session_range_adr_exhaustion(monkeypatch):
    """
    1) On 29 DTE MIDCPNIFTY options, Bear Put Spread must scale spread width above 75 pts
       and enforce |net_delta| >= 0.12 (never Net Delta -0.03).
    2) When total session range (day_high - day_low) >= 1.15x ATR with down_move >= 0.65x ATR
       without confirmed trend expansion, MIDCPNIFTY DAY_LOW_PROXIMITY must be suppressed.
    """
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    import pandas as pd
    from engine.detectors.index_put_setup import detect_index_put_setup
    import engine.daily_levels as dl_mod
    import engine.daily_levels as dl_gate_mod

    expiry_29d = (datetime.now() + timedelta(days=29)).strftime("%Y-%m-%d")

    def _opt(sym, strike, opt_type, ltp, delta, oi_chg, oi=500000):
        return SimpleNamespace(
            symbol=sym,
            strike=strike,
            option_type=opt_type,
            last_price=ltp,
            ltp=ltp,
            volume=25000,
            oi=oi,
            oi_change=oi_chg,
            pchange=8.0 if opt_type == "PE" else -8.0,
            delta=delta,
            iv=16.5,
            bid=ltp - 0.5,
            ask=ltp + 0.5,
            expiry=expiry_29d,
            lot_size=120,
        )

    chain = [
        _opt("MIDCPNIFTY26DEC14475PE", 14475.0, "PE", 278.2, -0.45, 0, oi=300000),
        _opt("MIDCPNIFTY26DEC14400PE", 14400.0, "PE", 246.2, -0.42, 0, oi=300000),
        _opt("MIDCPNIFTY26DEC14325PE", 14325.0, "PE", 210.0, -0.34, 0, oi=250000),
        _opt("MIDCPNIFTY26DEC14300PE", 14300.0, "PE", 195.0, -0.31, 0, oi=250000),
        _opt("MIDCPNIFTY26DEC14250PE", 14250.0, "PE", 172.0, -0.26, 0, oi=250000),
        _opt("MIDCPNIFTY26DEC14475CE", 14475.0, "CE", 265.0, 0.55, 150000, oi=1500000),
        _opt("MIDCPNIFTY26DEC14500CE", 14500.0, "CE", 250.0, 0.52, 200000, oi=2500000),
    ]

    bars = pd.DataFrame(
        [
            {"open": 14510.0, "high": 14520.15, "low": 14495.0, "close": 14498.0, "volume": 100000},
            {"open": 14498.0, "high": 14502.0, "low": 14470.0, "close": 14485.0, "volume": 120000},
            {"open": 14485.0, "high": 14490.0, "low": 14443.6, "close": 14478.0, "volume": 130000},
            {"open": 14478.0, "high": 14482.0, "low": 14468.0, "close": 14471.85, "volume": 140000},
        ],
        index=pd.date_range("2026-11-30 10:35", periods=4, freq="5min"),
    )

    dummy_dl = SimpleNamespace(
        pdh=14560.0,
        pdl=14320.0,
        pdc=14500.0,
        atr_14=120.0,
        camarilla={"h3": 14566.0, "h4": 14632.0, "l3": 14434.0, "l4": 14368.0, "l5": 14300.0},
        cpr={
            "pivot": 14460.0,
            "tc": 14470.0,
            "bc": 14450.0,
            "width_pct": 0.14,
            "is_narrow": False,
            "is_wide": False,
        },
    )
    monkeypatch.setattr(dl_mod, "get_daily_levels", lambda *a, **k: dummy_dl)
    monkeypatch.setattr(dl_gate_mod, "compute_daily_levels_from_prices", lambda *a, **k: dummy_dl)
    monkeypatch.setattr(
        dl_gate_mod,
        "evaluate_cpr_gate",
        lambda *a, **k: dl_gate_mod.CPRGateResult(
            is_vetoed=False,
            is_narrow=False,
            is_wide=False,
            cpr_type="AVERAGE",
            cpr_top=14470.0,
            cpr_bottom=14450.0,
            cpr_pivot=14460.0,
            cpr_width_pct=0.14,
            cpr_data=dummy_dl.cpr,
        ),
    )

    # Case A: Session range is not exhausted (atr=120, range=76.55) -> proximity spread check
    alerts_ok = detect_index_put_setup(
        underlying="MIDCPNIFTY",
        spot=14471.85,
        chain=chain,
        vwap=14485.0,
        day_high=14520.15,
        day_low=14443.6,
        prev_day_high=14560.0,
        prev_day_low=14320.0,
        prev_close=14500.0,
        ohlcv_5m=bars,
        ignore_time_gate=True,
    )
    assert len(alerts_ok) >= 1, "Expected Case A proximity alert before ADR exhaustion"
    a = alerts_ok[0]
    spread = (
        (a.metrics or {}).get("hedge_plan") or (a.actionable_plan or {}).get("hedge_plan") or {}
    )
    assert spread, "Expected hedge_plan to be populated for Case A"
    width = float(spread.get("strike_width") or 0.0)
    net_d = abs(float(spread.get("net_delta") or spread.get("net_spread_delta") or 0.0))
    assert width >= 150.0, f"29-DTE spread width too tight: {width}"
    assert net_d >= 0.12, f"29-DTE spread net_delta too low: {net_d}"
    assert a.stage == "PRIMED"
    assert "Est. Trigger Prem" in (a.summary or "")
    assert "Opt CMP" in (a.summary or "")

    # Case B: Exact MIDCPNIFTY 126.6% total session range exhaustion (atr=60.5, range=76.55)
    exhausted_dl = SimpleNamespace(
        pdh=14560.0,
        pdl=14320.0,
        pdc=14500.0,
        atr_14=60.5,
        camarilla={"h3": 14566.0, "h4": 14632.0, "l3": 14434.0, "l4": 14368.0, "l5": 14300.0},
        cpr={
            "pivot": 14460.0,
            "tc": 14470.0,
            "bc": 14450.0,
            "width_pct": 0.14,
            "is_narrow": False,
            "is_wide": False,
        },
    )
    monkeypatch.setattr(dl_mod, "get_daily_levels", lambda *a, **k: exhausted_dl)
    alerts_exh = detect_index_put_setup(
        underlying="MIDCPNIFTY",
        spot=14471.85,
        chain=chain,
        vwap=14485.0,
        day_high=14520.15,
        day_low=14443.6,
        prev_day_high=14560.0,
        prev_day_low=14320.0,
        prev_close=14500.0,
        ohlcv_5m=bars,
        ignore_time_gate=True,
    )
    assert len(alerts_exh) == 0


def test_scrutiny_rejects_terminal_adr_continuation_watch_not_classified_as_fade(monkeypatch):
    """
    A CONTINUATION DAY_LOW_PROXIMITY breakdown watch with DAY_HIGH_SUPPLY_REJECTION in signals
    and 126.6% ADR exhaustion MUST be rejected rather than misclassified as a Chop Mean-Reversion Fade.
    """
    from types import SimpleNamespace
    from engine.alert_scrutiny import AlertScrutinyAuditor

    auditor = AlertScrutinyAuditor(min_rr_ratio=1.5)
    monkeypatch.setattr(auditor, "_execute_fast_llm_scrutiny", lambda *a, **k: None)
    monkeypatch.setattr("market.order_book.get_depth_book", lambda *a, **k: None)

    alert = SimpleNamespace(
        symbol="MIDCPNIFTY 14475 PE",
        underlying_symbol="MIDCPNIFTY",
        underlying_spot=14471.85,
        alert_type="INDEX_PUT_SETUP",
        stage="PRIMED",
        direction="BEARISH",
        ltp=278.2,
        trigger_level=285.2,
        stop_loss=260.2,
        target_level=335.8,
        rvol=1.4,
        hedged_spread={"strategy": "BEAR_PUT_SPREAD"},
        actionable_plan={"style": "CONTINUATION", "recommended_vehicle": "HEDGED_SPREAD"},
        metrics={
            "trade_style": "CONTINUATION",
            "signals": ["DAY_HIGH_SUPPLY_REJECTION", "DAY_LOW_PROXIMITY"],
            "session_regime": {
                "regime": "CHOP_MEAN_REVERSION",
                "veto_breakout_chase": True,
                "favor_mean_reversion": True,
                "adr_exhaustion_pct": 126.6,
                "rationale": "ADR Exhaustion (126.6% consumed of 60.5 pts) on AVERAGE CPR (0.13%).",
            },
        },
        environment="TEST",
        is_live=False,
        alert_id="test-midcp-adr-cont",
    )

    res = auditor.scrutinize_alert(alert, timeout=0.0)
    assert res.status == "REJECTED"
    assert "CHOP REGIME CONVERGENCE" not in (res.logic_confirmation or "")


def test_outbox_worker_handles_free_telegram_channel_without_error(monkeypatch):
    """OutboxWorker must cleanly process FREE_TELEGRAM entries instead of throwing Unsupported outbox channel."""
    from types import SimpleNamespace
    from engine.outbox_worker import OutboxWorker
    import engine.auto_alert_engine as aae_mod

    alert_obj = SimpleNamespace(
        alert_id="aa-options-momentum-sensex-ce-84400-1130-20261130",
        dispatched_channels=["free_telegram"],
    )
    monkeypatch.setattr(aae_mod.auto_alert_engine, "get_alert_by_id", lambda aid: alert_obj)

    worker = OutboxWorker(store=SimpleNamespace())
    ok = worker.dispatch_channel_entry(
        {
            "outbox_id": "outbox-free-1",
            "alert_id": "aa-options-momentum-sensex-ce-84400-1130-20261130",
            "channel": "FREE_TELEGRAM",
            "payload": {
                "alert_id": "aa-options-momentum-sensex-ce-84400-1130-20261130",
                "channel": "FREE_TELEGRAM",
            },
        }
    )
    assert ok is True


def test_secondary_chain_canonicalizes_flattrade_noren_symbols_to_master(monkeypatch):
    """Secondary failover chains (e.g. Flattrade LODHA29DEC26C1300) must resolve to canonical exchange-master tickers."""
    from datetime import date
    from types import SimpleNamespace
    from market.options import _canonicalize_secondary_chain
    import market.contract_selection as cs_mod

    listed = [
        SimpleNamespace(
            symbol="NSE:LODHA26DEC1300CE",
            expiry=date(2026, 12, 29),
            strike=1300.0,
            option_type="CE",
            lot_size=450,
        ),
        SimpleNamespace(
            symbol="NSE:MOTHERSON26DEC167.5PE",
            expiry=date(2026, 12, 29),
            strike=167.5,
            option_type="PE",
            lot_size=6150,
        ),
    ]
    monkeypatch.setattr(cs_mod, "get_listed_contracts", lambda sym: listed)

    sec_chain = [
        SimpleNamespace(
            symbol="LODHA29DEC26C1300",
            expiry="29-DEC-2026",
            strike=1300.0,
            option_type="CE",
            lot_size=1,
        ),
        SimpleNamespace(
            symbol="MOTHERSON29DEC26P167.5",
            expiry="2026-12-29",
            strike=167.5,
            option_type="PE",
            lot_size=1,
        ),
    ]
    _canonicalize_secondary_chain(sec_chain, "LODHA")
    assert sec_chain[0].symbol == "NSE:LODHA26DEC1300CE"
    assert sec_chain[0].lot_size == 450
    assert sec_chain[1].symbol == "NSE:MOTHERSON26DEC167.5PE"
    assert sec_chain[1].lot_size == 6150


def test_session_regime_sentinel_fails_closed_without_synthetic_pct_bands(monkeypatch):
    """check_alert_session_regime must return None instead of fabricating ltp*1.01 / ltp*0.99 levels."""
    from types import SimpleNamespace
    from engine.session_regime_sentinel import check_alert_session_regime
    import engine.daily_levels as dl_mod
    import market.quotes as mq_mod

    monkeypatch.setenv("FORCE_REGIME_CHECK", "1")
    monkeypatch.setattr(dl_mod, "get_daily_levels", lambda *a, **k: None)
    monkeypatch.setattr(mq_mod, "get_quote", lambda *a, **k: {})

    alert = SimpleNamespace(
        symbol="RELIANCE",
        ltp=1384.4,
        metrics={},
        environment="TEST",
        is_live=False,
        alert_id="test-no-synth-regime",
    )
    res = check_alert_session_regime(alert)
    assert res is None


def test_commodity_macro_fails_closed_with_unavailable_status_no_dummy_prices(monkeypatch):
    """get_commodity_macro_snapshot must return status='UNAVAILABLE' and 0.0 instead of hardcoded fallback prices."""
    import market.commodity_macro as cm_mod
    import market.yfinance_provider as yf_mod

    cm_mod.clear_commodity_macro_cache()
    monkeypatch.setattr(
        yf_mod,
        "_get_yf",
        lambda: (_ for _ in ()).throw(RuntimeError("network down")),
    )
    snap = cm_mod.get_commodity_macro_snapshot(force_refresh=True)
    assert snap.status == "UNAVAILABLE"
    assert snap.energy.brent_ltp == 0.0
    assert snap.doctor_copper_gold_ratio == 0.0


def test_options_chain_integrity_endpoint_fetches_live_instead_of_22000_dummy(monkeypatch):
    """POST /skills/options_chain_integrity without explicit fields must NOT use 22000.0 / 2027-09-25 defaults."""
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from web.routers import intelligence_router
    import market.options as mopt_mod
    import market.quotes as mq_mod

    monkeypatch.setattr(
        mopt_mod,
        "get_options_chain",
        lambda *a, **k: [
            SimpleNamespace(
                strike=25900.0,
                option_type="CE",
                bid=120.0,
                ask=121.0,
                iv=15.0,
                oi=100000,
                volume=5000,
                expiry="2026-12-01",
            )
        ],
    )
    monkeypatch.setattr(mq_mod, "get_ltp", lambda *a, **k: 25894.35)

    app = FastAPI()
    app.include_router(intelligence_router, prefix="/skills")
    client = TestClient(app)

    res = client.post("/skills/options_chain_integrity", json={"symbol": "NIFTY"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["underlying_price"] == 25894.35
    assert data["expiry"] == "2026-12-01"


def test_commodity_macro_partial_and_per_leg_failures_have_zero_dummy_prices(monkeypatch):
    """Per-leg yfinance failures must stay 0.0 with UNAVAILABLE/DEGRADED status, never 104.0/2650.0/78.0."""
    from types import SimpleNamespace
    import market.commodity_macro as cm_mod
    import market.yfinance_provider as yf_mod

    cm_mod.clear_commodity_macro_cache()
    monkeypatch.setattr(
        yf_mod,
        "_get_yf",
        lambda: SimpleNamespace(
            Ticker=lambda sym: SimpleNamespace(fast_info={"lastPrice": 0.0, "previousClose": 0.0})
        ),
    )
    snap = cm_mod.get_commodity_macro_snapshot(force_refresh=True)
    assert snap.status == "UNAVAILABLE"
    assert snap.bullion.dxy_ltp == 0.0
    assert snap.bullion.us_10y_yield == 0.0
    assert snap.energy.brent_ltp == 0.0
    assert snap.energy.wti_ltp == 0.0


def test_flattrade_rate_gate_aborts_immediately_on_expired_thread_deadline():
    """Flattrade rate gate must honor Fyers/scanner thread deadline and abort immediately once expired."""
    import time
    from market.flattrade_rate_gate import FlattradeCallCategory, UnifiedFlattradeRateGate
    from market.fyers_rate_gate import set_thread_rate_deadline

    gate = UnifiedFlattradeRateGate(max_per_sec=1.0, max_per_min=60.0)
    prev = set_thread_rate_deadline(time.monotonic() - 1.0)
    try:
        t0 = time.monotonic()
        ok = gate.acquire(FlattradeCallCategory.DEPTH, timeout=25.0)
        elapsed = time.monotonic() - t0
        assert ok is False
        assert elapsed < 0.2
    finally:
        set_thread_rate_deadline(prev)


def test_options_desk_gex_skips_missing_iv_and_handles_unparsed_expiry_safely(monkeypatch):
    """Options desk GEX/IV skew must not raise ZeroDivisionError on unparsed expiry or inject 15% IV."""
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import web.routers.options_desk_api as oda_mod

    chain = [
        SimpleNamespace(
            symbol="NIFTY26DEC26000CE",
            strike=26000.0,
            option_type="CE",
            last_price=200.0,
            oi=100000,
            oi_change=1000,
            volume=5000,
            iv=0.0,
            delta=0.5,
            bid=199.0,
            ask=201.0,
            expiry="BAD_EXPIRY",
            lot_size=75,
        ),
        SimpleNamespace(
            symbol="NIFTY26DEC26000PE",
            strike=26000.0,
            option_type="PE",
            last_price=180.0,
            oi=90000,
            oi_change=500,
            volume=4000,
            iv=0.0,
            delta=-0.5,
            bid=179.0,
            ask=181.0,
            expiry="BAD_EXPIRY",
            lot_size=75,
        ),
    ]
    import web.skills as skills_mod

    quote_obj = SimpleNamespace(last_price=26000.0, change=10.0, change_pct=0.04)

    def _stub(*a, **k):
        return (quote_obj, chain, 26000.0, ["BAD_EXPIRY"], {"data_state": "LIVE"})

    monkeypatch.setattr(oda_mod, "_fetch_options_and_spot", _stub)
    monkeypatch.setattr(skills_mod, "_fetch_options_and_spot", _stub, raising=False)

    app = FastAPI()
    app.include_router(oda_mod.router)
    client = TestClient(app)

    res = client.get("/gex_snapshot?symbol=NIFTY")
    assert res.status_code == 200
    payload = res.json()["data"]
    assert payload.get("iv_skew") == []
    assert payload["gex_profile"][0]["net_gex"] == 0.0


def test_fast_llm_scrutiny_passes_thinking_budget_zero_unconditionally():
    """Fast-LLM scrutiny must pass thinking_budget=0 even when wrapped in CascadingLLMProvider."""
    from types import SimpleNamespace
    from engine.alert_scrutiny import AlertScrutinyAuditor

    captured: dict = {}

    class _FakeCascading:
        provider_name = "cascading"

        def chat(self, **kwargs):
            captured.update(kwargs)
            return '{"verdict":"APPROVED","score":84,"logic_confirmation":"ok","trap_risk_warning":"none","actionable_guidance":"go"}'

    auditor = AlertScrutinyAuditor()
    auditor._fast_provider = _FakeCascading()
    alert = SimpleNamespace(
        symbol="NIFTY",
        alert_type="INDEX_CALL_SETUP",
        direction="BULLISH",
        ltp=200.0,
        trigger_level=200.0,
        stop_loss=160.0,
        target_level=300.0,
        confidence=78,
        metrics={"spot": 26000.0},
        actionable_plan={},
    )
    res = auditor._execute_fast_llm_scrutiny(alert, flags={"rr_valid": True}, timeout=2.0)
    assert res is not None
    assert res.status == "APPROVED"
    assert captured.get("thinking_budget") == 0
    assert captured.get("max_tokens") == 500


def test_gemini_404_model_not_found_does_not_cooldown_keys_and_skips_to_next_model():
    """A 404 on a deprecated model name must fail over immediately to the next model without cooling down API keys."""
    from google.genai import types as genai_types
    from agent.core import GeminiProvider

    prov = GeminiProvider.__new__(GeminiProvider)
    prov.model = "gemini-dead-preview,gemini-3.6-flash"
    prov.registry = MagicMock()
    prov.system_prompt = "sys"
    prov.supports_tools = False
    prov.default_max_tokens = 1200
    prov._genai_types = genai_types
    prov._clients = [MagicMock(), MagicMock()]
    prov._client_cooldowns = {}
    prov._client_idx = 0
    prov._pool_lock = threading.Lock()
    prov._pace_request = lambda: None

    dead_sess = MagicMock()
    dead_sess.send_message.side_effect = RuntimeError(
        "404 not_found. {'error': {'code': 404, 'message': 'models/gemini-dead-preview is not found'}}"
    )
    ok_sess = MagicMock()
    ok_part = MagicMock()
    ok_part.function_call = None
    ok_part.text = "Recovered cleanly"
    ok_cand = MagicMock()
    ok_cand.content.parts = [ok_part]
    ok_resp = MagicMock()
    ok_resp.text = "Recovered cleanly"
    ok_resp.candidates = [ok_cand]
    ok_sess.send_message.return_value = ok_resp

    created_models = []

    def _create_side_effect(model=None, **kwargs):
        created_models.append(model)
        return dead_sess if model == "gemini-dead-preview" else ok_sess

    for c in prov._clients:
        c.chats.create.side_effect = _create_side_effect

    with patch("engine.telemetry.record_event"):
        out = prov.chat(messages=[{"role": "user", "content": "hi"}], stream=False)

    assert out == "Recovered cleanly"
    assert prov._client_cooldowns == {}
    assert created_models == ["gemini-dead-preview", "gemini-3.6-flash"]


def test_mcx_commodity_never_normalizes_to_nse_eq():
    """Commodities like CRUDEOIL must never leak into NSE:CRUDEOIL-EQ."""
    from market.quotes import normalize_instrument
    from market.websocket import _to_ws_symbol

    assert normalize_instrument("NSE:CRUDEOIL-EQ") == "MCX:CRUDEOIL"
    assert normalize_instrument("NSE:CRUDEOIL") == "MCX:CRUDEOIL"
    assert normalize_instrument("CRUDEOIL") == "MCX:CRUDEOIL"
    ws_sym = _to_ws_symbol("NSE:CRUDEOIL-EQ")
    assert ws_sym.startswith("MCX:CRUDEOIL")
    assert not ws_sym.startswith("NSE:")
