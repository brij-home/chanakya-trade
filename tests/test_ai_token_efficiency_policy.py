"""
tests/test_ai_token_efficiency_policy.py
────────────────────────────────────────
Production-grade regression suite covering:
  1. Effective-dated Dec 2026 / Jan 2027 LLM pricing & cliff warnings.
  2. Gemini 4 / Helium config normalization (strips sampling params & cached_content,
     applies thinking_level, service_tier=flex, output-token headroom).
  3. Cache-write opt-out gate ahead of 12 Jan 2027 1.25x surcharge.
  4. Reversible ObservationMemoStore (bounded LRU, slice pagination, reset_all).
  5. Insert-time compaction preserves byte-identical prefixes across multi-turn loops
     in Anthropic & OpenAI providers (no mid-history mutation by default).
  6. Test-isolated SQLite WAL persistence in platform.db.
  7. ToolRegistry sorted deterministic schemas, compact JSON, progressive search_tools,
     and fail-closed invoke_tool permission checks.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.llm_policy import (
    estimate_call_cost_usd,
    get_model_deadline_warnings,
    is_gemini_3_model,
    is_gemini_4_model,
    normalize_gemini_config_kwargs,
    should_opt_out_cache_write,
)
from agent.token_efficiency import (
    ObservationMemoStore,
    _persist_single_call_sqlite,
    compact_json_dumps,
    compact_tool_result_for_insert,
    estimate_messages_tokens,
    get_cache_cost_summary,
    get_observation_memo_store,
    load_cache_telemetry_history,
    needs_prefix_preserving_compaction,
    record_prompt_cache_telemetry,
    reset_all,
)
from agent.tools import ToolRegistry, build_registry


@pytest.fixture(autouse=True)
def _clean_telemetry():
    reset_all()
    yield
    reset_all()


class TestLLMPolicyDec2026:
    def test_model_family_detection(self):
        assert is_gemini_4_model("gemini-4-hydrogen") is True
        assert is_gemini_4_model("gemini-4-neon") is True
        assert is_gemini_4_model("gemini-helium") is True
        assert is_gemini_4_model("gemini-3.8-flash") is False
        assert is_gemini_3_model("gemini-3.8-flash") is True
        assert is_gemini_3_model("gemini-4-carbon") is False

    def test_gemini4_strips_sampling_and_cached_content_and_applies_flex(self):
        from google.genai import types

        cfg, meta = normalize_gemini_config_kwargs(
            "gemini-helium",
            {
                "system_instruction": "static rules",
                "temperature": 0.2,
                "top_p": 0.9,
                "top_k": 32,
                "cached_content": "cachedContents/old-id",
                "max_output_tokens": 500,
            },
            types,
            thinking_level="low",
            service_tier="flex",
            cache_mode="off",
            est_prompt_tokens=6000,
            is_single_turn=True,
        )
        assert "temperature" not in cfg
        assert "top_p" not in cfg
        assert "top_k" not in cfg
        assert "cached_content" not in cfg
        assert set(meta["stripped_params"]) == {"temperature", "top_p", "top_k", "cached_content"}
        assert cfg["service_tier"] == types.ServiceTier.FLEX
        assert cfg["max_output_tokens"] == 2048  # headroom floor for non-minimal thinking
        assert meta["thinking_level"] == "low"
        assert meta["cache_write_opt_out"] is True

    def test_gemini4_minimal_thinking_keeps_tight_output_cap(self):
        from google.genai import types

        cfg, meta = normalize_gemini_config_kwargs(
            "gemini-4-hydrogen",
            {"max_output_tokens": 500},
            types,
            thinking_budget=0,
        )
        assert meta["thinking_level"] == "minimal"
        assert cfg["max_output_tokens"] == 500

    def test_gemini3_clamps_xhigh_to_high(self):
        from google.genai import types

        _, meta = normalize_gemini_config_kwargs(
            "gemini-3.8-flash",
            {"temperature": 0.1},
            types,
            thinking_level="xhigh",
        )
        assert meta["thinking_level"] == "high"

    def test_cache_write_opt_out_effective_date(self):
        assert (
            should_opt_out_cache_write(
                5000,
                is_single_turn=True,
                cache_mode="auto",
                model_name="gemini-4-hydrogen",
                as_of_date=date(2026, 12, 19),
            )
            is False
        )
        assert (
            should_opt_out_cache_write(
                5000,
                is_single_turn=True,
                cache_mode="auto",
                model_name="gemini-4-hydrogen",
                as_of_date=date(2027, 1, 12),
            )
            is True
        )
        assert (
            should_opt_out_cache_write(
                2000,
                is_single_turn=True,
                cache_mode="auto",
                model_name="gemini-4-hydrogen",
                as_of_date=date(2027, 1, 15),
            )
            is False
        )
        assert (
            should_opt_out_cache_write(
                5000,
                is_single_turn=False,
                cache_mode="auto",
                model_name="gemini-4-hydrogen",
                as_of_date=date(2027, 1, 15),
            )
            is False
        )

    def test_effective_dated_pricing_and_cliff_warnings(self):
        stats = {
            "input_tokens": 1_000_000,
            "cached_tokens": 1_000_000,
            "cache_write_tokens": 0,
            "output_tokens": 1_000_000,
            "thought_tokens": 0,
        }
        # Gemini 3.8 Flash doubles on 1 Jan 2027
        promo = estimate_call_cost_usd(
            "gemini", "gemini-3.8-flash", stats, as_of_date=date(2026, 12, 19)
        )
        post = estimate_call_cost_usd(
            "gemini", "gemini-3.8-flash", stats, as_of_date=date(2027, 1, 1)
        )
        assert promo == pytest.approx(0.75 + 0.075 + 3.75)
        assert post == pytest.approx(1.50 + 0.15 + 7.50)

        # Gemini Helium Flex is 50% off Standard
        std_h = estimate_call_cost_usd(
            "gemini", "gemini-helium", stats, service_tier="standard", as_of_date=date(2026, 12, 19)
        )
        flex_h = estimate_call_cost_usd(
            "gemini", "gemini-helium", stats, service_tier="flex", as_of_date=date(2026, 12, 19)
        )
        assert flex_h == pytest.approx(std_h * 0.5)

        # Unknown model yields 0.0 (never fabricated)
        assert estimate_call_cost_usd("custom", "mystery-model-x", stats) == 0.0

        # Gemini 4 cache-write surcharge applies 12 Jan 2027 (Batch exempt)
        w_stats = {
            "input_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 1_000_000,
            "output_tokens": 0,
            "thought_tokens": 0,
        }
        assert estimate_call_cost_usd(
            "gemini", "gemini-4-hydrogen", w_stats, as_of_date=date(2026, 12, 19)
        ) == pytest.approx(1.50)
        assert estimate_call_cost_usd(
            "gemini", "gemini-4-hydrogen", w_stats, as_of_date=date(2027, 1, 12)
        ) == pytest.approx(1.875)
        assert estimate_call_cost_usd(
            "gemini",
            "gemini-4-hydrogen",
            w_stats,
            service_tier="batch",
            as_of_date=date(2027, 1, 12),
        ) == pytest.approx(0.75)

        warnings = get_model_deadline_warnings(as_of_date=date(2026, 12, 19))
        codes = {w["code"] for w in warnings}
        assert {
            "GEMINI_38_FLASH_PROMO_END",
            "GEMINI_4_CACHE_WRITE_SURCHARGE",
            "OPENAI_GPT4O_SHUTDOWN",
        } <= codes


class TestMemoStoreAndPersistence:
    def test_insert_time_compaction_and_memo_pagination(self):
        store = ObservationMemoStore(max_entries=16, max_total_bytes=64_000)
        big = {"rows": [{"k": i, "v": "payload_" * 10} for i in range(60)]}
        stub_str = compact_tool_result_for_insert(
            big, tool_name="get_options_chain", max_chars=800, store=store
        )
        assert "_memo_id" in stub_str
        assert len(stub_str) < 800
        page1 = store.get("memo_0001", offset=0, max_chars=500)
        assert page1["found"] is True
        assert page1["returned_chars"] == 500
        assert page1["remaining_chars"] > 0
        missing = store.get("memo_9999")
        assert missing["found"] is False

    def test_compact_json_dumps_has_no_whitespace(self):
        encoded = compact_json_dumps({"a": 1, "b": [2, 3]})
        assert encoded == '{"a":1,"b":[2,3]}'

    def test_compaction_threshold_and_cost_summary(self):
        msgs = [{"role": "user", "content": "x" * 16_000}]
        assert estimate_messages_tokens(msgs) == 4000
        assert needs_prefix_preserving_compaction(msgs, token_threshold=24000) is False
        big_msgs = [{"role": "user", "content": "x" * 100_000}]
        assert needs_prefix_preserving_compaction(big_msgs, token_threshold=24000) is True

        fake = SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=2000,
                cached_content_token_count=8000,
                candidates_token_count=200,
                thoughts_token_count=300,
            )
        )
        record_prompt_cache_telemetry(
            "gemini", "gemini-helium", fake, service_tier="flex", persist=False
        )
        cost = get_cache_cost_summary()["gemini:gemini-helium"]
        assert cost["cache_hit_pct"] == 80.0
        assert cost["thought_share_pct"] == 60.0
        assert cost["est_cost_usd"] > 0.0

    def test_isolated_sqlite_wal_persistence(self, tmp_path):
        db = tmp_path / "platform.db"
        stats = {
            "input_tokens": 1000,
            "cached_tokens": 4000,
            "cache_write_tokens": 0,
            "output_tokens": 250,
            "thought_tokens": 50,
        }
        assert (
            _persist_single_call_sqlite("gemini", "gemini-helium", "flex", stats, 0.002, db_path=db)
            is True
        )
        rows = load_cache_telemetry_history(limit=10, db_path=db)
        assert len(rows) == 1
        assert rows[0]["model"] == "gemini-helium"
        assert rows[0]["service_tier"] == "flex"
        assert rows[0]["cached_tokens"] == 4000


class TestPrefixStabilityInProviders:
    def test_anthropic_does_not_mutate_prior_tool_messages_by_default(self, monkeypatch):
        from agent.providers_anthropic import AnthropicProvider

        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        monkeypatch.delenv("LLM_LEGACY_MIDLOOP_MASK", raising=False)
        mock_sdk = MagicMock()
        mock_client = MagicMock()
        mock_sdk.Anthropic.return_value = mock_client
        mock_client.messages.create.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="ok")],
            usage=SimpleNamespace(
                input_tokens=100,
                cache_read_input_tokens=900,
                cache_creation_input_tokens=0,
                output_tokens=10,
            ),
        )
        old_payload = "A" * 600
        msgs = [
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": old_payload}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "B" * 600}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t3", "content": "C" * 600}],
            },
        ]
        with patch.dict("sys.modules", {"anthropic": mock_sdk}):
            prov = AnthropicProvider("claude-sonnet-5-5", ToolRegistry(), "sys")
            prov._call_round(msgs, tools=None)
            sent_msgs = mock_client.messages.create.call_args.kwargs["messages"]
            assert sent_msgs[0]["content"][0]["content"] == old_payload

    def test_openai_forwards_flex_and_cache_key_only_on_openai_host(self, monkeypatch):
        from agent.providers_openai import OpenAIProvider

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.delenv("LLM_LEGACY_MIDLOOP_MASK", raising=False)
        mock_sdk = MagicMock()
        mock_client = MagicMock()
        mock_sdk.OpenAI.return_value = mock_client
        mock_client.chat.completions.create.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop", message=SimpleNamespace(content="ok", tool_calls=None)
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=100, completion_tokens=10, prompt_tokens_details=None
            ),
        )
        old_payload = "X" * 600
        msgs = [
            {"role": "tool", "tool_call_id": "1", "content": old_payload},
            {"role": "tool", "tool_call_id": "2", "content": "Y" * 600},
            {"role": "tool", "tool_call_id": "3", "content": "Z" * 600},
        ]
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            oai = OpenAIProvider("gpt-6-luna", ToolRegistry(), "sys")
            oai._call_round(msgs, tools=None, service_tier="flex", prompt_cache_key="desk-v1")
            kw = mock_client.chat.completions.create.call_args.kwargs
            assert kw["service_tier"] == "flex"
            assert kw["prompt_cache_key"] == "desk-v1"
            assert kw["messages"][0]["content"] == old_payload

            groq = OpenAIProvider(
                "qwen/qwen3.8-27b",
                ToolRegistry(),
                "sys",
                base_url="https://api.groq.com/openai/v1",
                api_key="gsk-test",
            )
            groq._call_round(msgs, tools=None, service_tier="flex", prompt_cache_key="desk-v1")
            gkw = mock_client.chat.completions.create.call_args.kwargs
            assert "service_tier" not in gkw
            assert "prompt_cache_key" not in gkw


class TestProgressiveToolDiscovery:
    def test_sorted_schemas_search_and_fail_closed_invoke(self):
        reg = ToolRegistry()
        reg.register(
            "zeta_tool",
            "Inspect options chain gamma",
            {"type": "object", "properties": {}},
            lambda: {"ok": True},
            is_read_only=True,
        )
        reg.register(
            "alpha_order",
            "Mutate live order state",
            {"type": "object", "properties": {}},
            lambda: {"placed": True},
            is_destructive=True,
        )
        reg.register(
            "beta_blocked",
            "Denied tool",
            {"type": "object", "properties": {}},
            lambda: {"x": 1},
            permission="deny",
        )
        assert [t["name"] for t in reg.anthropic_schema()] == ["alpha_order", "zeta_tool"]
        assert [t["function"]["name"] for t in reg.openai_schema()] == ["alpha_order", "zeta_tool"]

        hits = reg.search_tools("options gamma", limit=5, include_schema=False)
        assert hits[0]["name"] == "zeta_tool"
        assert "parameters" not in hits[0]

        denied = reg.invoke_tool("alpha_order", {})
        assert denied.get("permission_denied") is True

        full_reg = build_registry()
        get_observation_memo_store().put("0123456789abcdef", tool_name="unit")
        memo_res = full_reg.invoke_tool(
            "read_tool_memo", {"memo_id": "memo_0001", "max_chars": 200}
        )
        assert memo_res["found"] is True
        assert memo_res["content"] == "0123456789abcdef"


class TestInteractionsAdapterAndHotPaths:
    def test_interactions_adapter_builds_stateful_and_ephemeral_requests(self):
        from agent.gemini_interactions import build_interaction_request, run_interaction

        req1, meta1 = build_interaction_request(
            "gemini-helium",
            "Analyze NIFTY setup",
            system_instruction="Static rules",
            max_output_tokens=500,
            thinking_level="low",
            service_tier="flex",
            cache_mode="off",
            est_prompt_tokens=6000,
            send_cache_control=True,
        )
        assert req1["system_instruction"] == "Static rules"
        assert req1["service_tier"] == "flex"
        assert req1["store"] is False
        assert req1["generation_config"] == {"thinking_level": "low", "max_output_tokens": 2048}
        assert req1["extra_body"] == {"cache_control": {"mode": "off"}}
        assert "temperature" not in req1["generation_config"]
        assert meta1["cache_control_emitted"] is True

        # Stateful chained turn keeps previous_interaction_id and skips re-sending system prompt
        req2, meta2 = build_interaction_request(
            "gemini-helium",
            "Follow-up",
            previous_interaction_id="int_abc123",
            system_instruction="Static rules",
            thinking_level="minimal",
            max_output_tokens=400,
        )
        assert req2["previous_interaction_id"] == "int_abc123"
        assert "system_instruction" not in req2
        assert "store" not in req2
        assert req2["generation_config"]["max_output_tokens"] == 400
        assert meta2["stateful_chain"] is True

        fake_client = MagicMock()
        fake_client.interactions.create.return_value = SimpleNamespace(
            id="int_next",
            output_text='{"ok":true}',
            outputs=[
                SimpleNamespace(
                    type="function_call",
                    id="fc_1",
                    name="get_quote",
                    arguments={"symbol": "NIFTY"},
                )
            ],
            usage=SimpleNamespace(
                total_input_tokens=1000,
                total_cached_tokens=4000,
                total_output_tokens=120,
                total_thought_tokens=80,
            ),
        )
        res = run_interaction(fake_client, "gemini-helium", "Go", service_tier="flex")
        assert res["interaction_id"] == "int_next"
        assert res["text"] == '{"ok":true}'
        assert res["tool_calls"][0]["name"] == "get_quote"
        cost = get_cache_cost_summary()["gemini:gemini-helium"]
        assert cost["cache_hit_pct"] == 80.0

    def test_telemetry_ipc_and_sse_compact_roundtrip(self):
        from engine.telemetry_ipc import (
            _MAX_IPC_PAYLOAD_BYTES,
            _decode_json_frame,
            _encode_json_frame,
        )
        from web.sse import _dumps_compact

        payload = {"channel": "alerts", "seq": 7, "nested": {"x": [1, 2, 3]}}
        raw = _encode_json_frame(payload)
        assert b" " not in raw
        assert _decode_json_frame(raw) == payload
        assert _decode_json_frame(b"x" * (_MAX_IPC_PAYLOAD_BYTES + 1)) is None
        assert _dumps_compact({"a": 1, "b": 2}) == '{"a":1,"b":2}'

    def test_credentials_and_call_sites_modernized(self):
        from pathlib import Path

        creds_src = Path("config/credentials.py").read_text(encoding="utf-8")
        assert "gpt-4o" not in creds_src.lower()
        assert "claude-sonnet-4" not in creds_src.lower()
        qs_src = Path("agent/quick_scan.py").read_text(encoding="utf-8")
        assert 'thinking_level="minimal"' in qs_src
        assert 'cache_mode="off"' in qs_src
        da_src = Path("agent/deep_agent.py").read_text(encoding="utf-8")
        assert "compact_json_dumps(result)" in da_src
        assert 'thinking_level="low"' in da_src


class TestWave16HygieneAndDiscovery:
    def test_discover_tools_meta_tool_and_minimal_scope(self):
        from agent.token_efficiency import DOMAIN_TOOL_SCOPES, resolve_scoped_tools

        scoped = resolve_scoped_tools(True, None, domain="discovery")
        assert scoped == {"discover_tools", "get_quote", "read_tool_memo"}
        assert "discovery" in DOMAIN_TOOL_SCOPES

        full_reg = build_registry()
        assert len(full_reg.scoped_names("discovery")) == 3
        hits = full_reg.invoke_tool("discover_tools", {"query": "options gamma", "limit": 5})
        assert isinstance(hits, list) and len(hits) >= 1
        assert all("name" in h and "parameters" not in h for h in hits)

    def test_logistic_regression_helper_and_exa_modern_api(self):
        from pathlib import Path

        from alpha.meta_model_trainer import _make_logistic_regression

        clf = _make_logistic_regression(0.25, max_iter=50, random_state=42)
        assert clf.max_iter == 50
        ws_src = Path("agent/web_search.py").read_text(encoding="utf-8")
        assert "exa.search_and_contents(" not in ws_src
        assert "exa.search(" in ws_src
        assert 'contents={"text": {"max_characters": 500}}' in ws_src
