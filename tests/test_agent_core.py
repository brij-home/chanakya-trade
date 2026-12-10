"""Tests for agent/core.py — provider selection, model defaults, message helpers."""

import pytest
from unittest.mock import patch, MagicMock

from agent.core import (
    _default_model,
    _user_msg,
    _assistant_msg,
    _auto_detect_provider,
    get_provider,
    PROVIDER_OPENAI,
    PROVIDER_GEMINI,
    PROVIDER_ANTHROPIC,
    PROVIDER_CLAUDE_CLI,
    PROVIDER_OLLAMA,
    PROVIDER_GEMINI_SUB,
    OPENAI_DEFAULT_MODEL,
    GEMINI_DEFAULT_MODEL,
    ANTHROPIC_DEFAULT_MODEL,
    OLLAMA_DEFAULT_MODEL,
    ClaudeCLIProvider,
    OpenAIProvider,
    MAX_TOOL_ROUNDS,
    ALL_PROVIDERS,
    _print_tool_call,
)


# ── Default model selection ──────────────────────────────────


@pytest.fixture(autouse=True)
def clean_model_env(monkeypatch):
    """Ensure local .env model configurations do not contaminate default model unit tests."""
    for var in [
        "AI_MODEL",
        "AI_FAST_MODEL",
        "AI_DEEP_MODEL",
        "AI_FAST_PROVIDER",
        "AI_DEEP_PROVIDER",
        "ANTHROPIC_MODEL",
        "GEMINI_MODEL",
        "OPENAI_MODEL",
        "OLLAMA_MODEL",
    ]:
        monkeypatch.delenv(var, raising=False)


class TestDefaultModel:
    def test_openai(self):

        assert _default_model(PROVIDER_OPENAI) == OPENAI_DEFAULT_MODEL

    def test_gemini(self):
        assert _default_model(PROVIDER_GEMINI) == GEMINI_DEFAULT_MODEL

    def test_anthropic(self):
        assert _default_model(PROVIDER_ANTHROPIC) == ANTHROPIC_DEFAULT_MODEL

    def test_ollama(self):
        assert _default_model(PROVIDER_OLLAMA) == OLLAMA_DEFAULT_MODEL

    def test_unknown_falls_back_to_anthropic(self):
        assert _default_model("unknown") == ANTHROPIC_DEFAULT_MODEL

    def test_claude_cli_gets_anthropic_model(self):
        assert _default_model(PROVIDER_CLAUDE_CLI) == ANTHROPIC_DEFAULT_MODEL

    def test_gemini_sub(self):
        assert _default_model(PROVIDER_GEMINI_SUB) == GEMINI_DEFAULT_MODEL


def _clear_all_ai_keys(monkeypatch):
    keys = [
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GEMINI_API_KEYS",
        "GOOGLE_API_KEY",
        "GROQ_API_KEY",
        "NVIDIA_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_SESSION_TOKEN",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "AI_PROVIDER",
        "AI_MODEL",
    ]
    for k in keys:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("config.credentials.get_credential", lambda *a, **kw: None)


# ── Auto-detect provider ────────────────────────────────────


class TestAutoDetectProvider:
    def test_openai_key_detected(self, monkeypatch):
        _clear_all_ai_keys(monkeypatch)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        assert _auto_detect_provider() == PROVIDER_OPENAI

    def test_anthropic_key_detected(self, monkeypatch):
        _clear_all_ai_keys(monkeypatch)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        assert _auto_detect_provider() == PROVIDER_ANTHROPIC

    def test_gemini_key_detected(self, monkeypatch):
        _clear_all_ai_keys(monkeypatch)
        monkeypatch.setenv("GEMINI_API_KEY", "AIza-test")
        assert _auto_detect_provider() == PROVIDER_GEMINI


# ── Message helpers ──────────────────────────────────────────


class TestMessageHelpers:
    def test_user_msg(self):
        msg = _user_msg("hello")
        assert msg["role"] == "user"
        assert msg["content"] == "hello"

    def test_assistant_msg(self):
        msg = _assistant_msg("response")
        assert msg["role"] == "assistant"
        assert msg["content"] == "response"

    def test_user_msg_empty(self):
        msg = _user_msg("")
        assert msg["content"] == ""

    def test_assistant_msg_multiline(self):
        msg = _assistant_msg("line1\nline2")
        assert "\n" in msg["content"]


# ── Provider constants ───────────────────────────────────────


class TestProviderConstants:
    def test_all_providers_list(self):
        assert PROVIDER_ANTHROPIC in ALL_PROVIDERS
        assert PROVIDER_OPENAI in ALL_PROVIDERS
        assert PROVIDER_GEMINI in ALL_PROVIDERS
        assert PROVIDER_CLAUDE_CLI in ALL_PROVIDERS
        assert PROVIDER_OLLAMA in ALL_PROVIDERS

    def test_max_tool_rounds(self):
        assert MAX_TOOL_ROUNDS > 0
        assert isinstance(MAX_TOOL_ROUNDS, int)


# ── OpenAI provider (mocked) ────────────────────────────────


class TestOpenAIProvider:
    def test_construction_with_env_key(self, monkeypatch):
        """OpenAIProvider should construct when OPENAI_API_KEY is set."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")

        # Mock the openai import
        mock_sdk = MagicMock()
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.core import OpenAIProvider
            from agent.tools import build_registry

            reg = build_registry()
            p = OpenAIProvider(
                model="gpt-4o",
                registry=reg,
                system_prompt="test",
            )
            assert "OpenAI" in p.provider_name

    def test_custom_base_url_in_provider_name(self, monkeypatch):
        """Custom base URL should show in provider_name."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        mock_sdk = MagicMock()
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.core import OpenAIProvider
            from agent.tools import build_registry

            reg = build_registry()
            p = OpenAIProvider(
                model="llama3",
                registry=reg,
                system_prompt="test",
                base_url="http://localhost:11434/v1",
            )
            assert "localhost" in p.provider_name

    def test_multi_key_pooling(self, monkeypatch):
        """OpenAIProvider should support multiple comma-separated keys and show pooled count."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-key1, sk-key2, sk-key3")
        mock_sdk = MagicMock()
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.core import OpenAIProvider
            from agent.tools import build_registry

            reg = build_registry()
            p = OpenAIProvider(
                model="gpt-4o",
                registry=reg,
                system_prompt="test",
            )
            assert len(p._api_keys) == 3
            assert "3 keys pooled" in p.provider_name

            # Test round-robin client retrieval
            idx1, _ = p._get_active_client()
            idx2, _ = p._get_active_client()
            assert idx1 != idx2

    def test_pool_cooldown_circuit_breaker(self, monkeypatch):
        """OpenAIProvider should detect pool cooldown and fast-fail without calling API."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-single-key")
        mock_sdk = MagicMock()
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.core import OpenAIProvider
            from agent.tools import build_registry

            reg = build_registry()
            p = OpenAIProvider(
                model="gpt-4o",
                registry=reg,
                system_prompt="test",
            )
            assert p.is_pool_available() is True

            # Put the key on cooldown
            p._mark_key_cooldown(0, cooldown_seconds=60.0)
            assert p.is_pool_available() is False

            # Attempting chat must fast-fail with RuntimeError and ZERO calls to openai client
            with pytest.raises(
                RuntimeError, match="Rate limit cooldown active across all pooled API keys"
            ):
                p.chat(messages=[{"role": "user", "content": "hello"}], stream=False)

            # Verify no chat completions were dispatched over the network
            assert mock_sdk.OpenAI.return_value.chat.completions.create.call_count == 0

    def test_max_tokens_passed_to_completions(self, monkeypatch):
        """OpenAIProvider should pass max_tokens to completions.create to avoid default 4096 reservation."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        mock_sdk = MagicMock()
        mock_client = MagicMock()
        mock_sdk.OpenAI.return_value = mock_client
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock(message=MagicMock(content="result text", tool_calls=None))]
        mock_client.chat.completions.create.return_value = mock_resp

        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.core import OpenAIProvider
            from agent.tools import build_registry

            p = OpenAIProvider(model="gpt-4o", registry=build_registry(), system_prompt="test")
            res = p.chat([{"role": "user", "content": "hi"}], stream=False, max_tokens=250)
            assert res == "result text"
            assert mock_client.chat.completions.create.call_count == 1
            call_kwargs = mock_client.chat.completions.create.call_args[1]
            assert call_kwargs.get("max_tokens") == 250


# ── Anthropic provider (mocked) ──────────────────────────────


class TestAnthropicProvider:
    def test_missing_key_raises(self, monkeypatch):
        """AnthropicProvider should raise when no API key available."""
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setenv("_CLI_BATCH_MODE", "1")  # prevent interactive prompt
        mock_sdk = MagicMock()
        with (
            patch.dict("sys.modules", {"anthropic": mock_sdk}),
            patch("config.credentials._kr_get", return_value=None),
        ):
            from agent.core import AnthropicProvider
            from agent.tools import build_registry

            reg = build_registry()
            with pytest.raises(RuntimeError):
                AnthropicProvider(
                    model="claude-opus-4-5",
                    registry=reg,
                    system_prompt="test",
                )


# ── Claude CLI provider ─────────────────────────────────────


class TestClaudeCLIProvider:
    def test_missing_cli_raises(self, monkeypatch):
        """ClaudeCLIProvider should raise if claude CLI is not found."""
        import shutil

        with patch.object(shutil, "which", return_value=None):
            from agent.tools import build_registry

            reg = build_registry()
            with pytest.raises(RuntimeError, match="Claude CLI not found"):
                ClaudeCLIProvider(
                    model="claude-opus-4-5",
                    registry=reg,
                    system_prompt="test",
                )

    def test_provider_name(self, monkeypatch):
        """Provider name should mention subscription."""
        with patch("shutil.which", return_value="/usr/bin/claude"):
            from agent.tools import build_registry

            reg = build_registry()
            p = ClaudeCLIProvider(
                model="claude-opus-4-5",
                registry=reg,
                system_prompt="test",
            )
            assert "Subscription" in p.provider_name or "CLI" in p.provider_name


# ── Print tool call ──────────────────────────────────────────


class TestPrintToolCall:
    def test_does_not_raise(self):
        """_print_tool_call should not raise on any input."""
        _print_tool_call("get_quote", {"symbol": "RELIANCE"})
        _print_tool_call("unknown_tool", {})
        _print_tool_call("tool", {"a": 1, "b": [1, 2, 3]})


# ── Ollama provider ──────────────────────────────────────────


class TestOllamaProvider:
    """Ollama routes through OpenAIProvider with a local base_url. No API key needed."""

    def _mock_sdk(self):
        return MagicMock()

    def test_get_provider_ollama_returns_openai_provider(self, monkeypatch):
        """get_provider('ollama') should return an OpenAIProvider instance."""
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        mock_sdk = self._mock_sdk()
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.tools import build_registry

            p = get_provider(provider="ollama", registry=build_registry())
        assert isinstance(p, OpenAIProvider)

    def test_default_model_is_llama31(self):
        """Default Ollama model should be llama3.1 or llama3.3."""
        assert _default_model(PROVIDER_OLLAMA) == OLLAMA_DEFAULT_MODEL
        assert OLLAMA_DEFAULT_MODEL in ("llama3.1", "llama3.3")

    def test_default_base_url_is_localhost(self, monkeypatch):
        """Without OLLAMA_BASE_URL set, should use localhost:11434."""
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        mock_sdk = self._mock_sdk()
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.tools import build_registry

            p = get_provider(provider="ollama", registry=build_registry())
        assert "localhost" in p.provider_name
        assert "11434" in p.provider_name

    def test_custom_base_url_via_env(self, monkeypatch):
        """OLLAMA_BASE_URL env var should override the default endpoint."""
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://192.168.1.10:11434/v1")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        mock_sdk = self._mock_sdk()
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.tools import build_registry

            p = get_provider(provider="ollama", registry=build_registry())
        assert "192.168.1.10" in p.provider_name

    def test_custom_model_via_env(self, monkeypatch):
        """OLLAMA_MODEL env var should override the default model."""
        monkeypatch.setenv("OLLAMA_MODEL", "mistral-nemo")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        mock_sdk = self._mock_sdk()
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.tools import build_registry

            p = get_provider(provider="ollama", registry=build_registry())
        assert p.model == "mistral-nemo"

    def test_auto_detect_from_ollama_base_url(self, monkeypatch):
        """Setting OLLAMA_BASE_URL should auto-detect Ollama as the provider."""
        _clear_all_ai_keys(monkeypatch)
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
        assert _auto_detect_provider() == PROVIDER_OLLAMA

    def test_auto_detect_from_ollama_model_env(self, monkeypatch):
        """Setting OLLAMA_MODEL should auto-detect Ollama as the provider."""
        _clear_all_ai_keys(monkeypatch)
        monkeypatch.setenv("OLLAMA_MODEL", "qwen2.5-coder")
        assert _auto_detect_provider() == PROVIDER_OLLAMA

    def test_provider_name_includes_model(self, monkeypatch):
        """provider_name should show host and model for Ollama."""
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        mock_sdk = self._mock_sdk()
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.tools import build_registry

            p = get_provider(provider="ollama", registry=build_registry())
        # Should look like "localhost:11434 / llama3.1"
        assert OLLAMA_DEFAULT_MODEL in p.provider_name

    def test_no_api_key_required(self, monkeypatch):
        """Ollama should construct without any API key in the environment."""
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        mock_sdk = self._mock_sdk()
        # Should not raise even with no keys set
        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.tools import build_registry

            p = get_provider(provider="ollama", registry=build_registry())
        assert p is not None


class TestExtractSymbol:
    """Verify symbol extraction for leading digits, natural names, and noise filtering."""

    def test_extract_leading_digit_symbols(self):
        from agent.core import extract_symbol

        assert extract_symbol("analyze 63MOONS") == "63MOONS"
        assert extract_symbol("what about 3MINDIA?") == "3MINDIA"
        assert extract_symbol("check 5PAISA") == "5PAISA"
        assert extract_symbol("20MICRONS technicals") == "20MICRONS"

    def test_extract_natural_names(self):
        from agent.core import extract_symbol

        assert extract_symbol("63 moons technologies") == "63MOONS"
        assert extract_symbol("analyze reliance") == "RELIANCE"
        assert extract_symbol("hdfc bank report") == "HDFCBANK"

    def test_extract_explicit_prefix(self):
        from agent.core import extract_symbol

        assert extract_symbol("look at NSE:63MOONS") == "63MOONS"
        assert extract_symbol("quote for BSE:RELIANCE") == "RELIANCE"

    def test_extract_noise_suppression(self):
        from agent.core import extract_symbol

        assert extract_symbol("outlook for 2026") == ""
        assert extract_symbol("what is 100?") == ""

    def test_extract_user_context_sentence(self):
        from agent.core import extract_symbol

        msg = "when analyzing I see I don’t have access to real‑time market data for **63MOONS (NSE)** at the moment"
        assert extract_symbol(msg) == "63MOONS"


class TestKeyPoolThreadSafety:
    """Verify thread-safe concurrent access to multi-key pooling in providers."""

    def test_concurrent_key_pool_access(self, monkeypatch):
        import concurrent.futures
        from agent.core import OpenAIProvider
        from agent.tools import ToolRegistry

        monkeypatch.setenv("OPENAI_API_KEY", "key1,key2,key3,key4")
        registry = ToolRegistry()
        provider = OpenAIProvider("gpt-4o", registry, "You are an assistant")

        assert len(provider._clients) == 4

        def worker(w_id: int):
            for _ in range(100):
                idx, client = provider._get_active_client()
                if w_id % 2 == 0:
                    provider._mark_key_cooldown(idx, cooldown_seconds=0.01)
                _ = provider.is_pool_available()
                _ = provider._earliest_resume()

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(worker, i) for i in range(8)]
            for f in futures:
                f.result()


class TestOpenAIContextFailover:
    """Verify that 413 / request too large triggers model failover without putting keys on cooldown."""

    def test_413_tpm_triggers_model_failover(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key-1,sk-test-key-2")
        mock_sdk = MagicMock()
        mock_client_1 = MagicMock()
        mock_client_2 = MagicMock()
        mock_sdk.OpenAI.side_effect = [mock_client_1, mock_client_2]

        err_413 = RuntimeError(
            "Error code: 413 - {'error': {'message': 'Request too large for model `openai/gpt-oss-120b` on tokens per minute (TPM): Limit 8000, Requested 8705'}}"
        )

        mock_resp = MagicMock()
        mock_resp.choices = [
            MagicMock(message=MagicMock(content="fallback success", tool_calls=None))
        ]

        def completions_create(**kwargs):
            if kwargs.get("model") == "openai/gpt-oss-120b":
                raise err_413
            return mock_resp

        mock_client_1.chat.completions.create.side_effect = completions_create
        mock_client_2.chat.completions.create.side_effect = completions_create

        with patch.dict("sys.modules", {"openai": mock_sdk}):
            from agent.core import OpenAIProvider
            from agent.tools import ToolRegistry

            p = OpenAIProvider(
                model="openai/gpt-oss-120b,qwen/qwen3.8-27b",
                registry=ToolRegistry(),
                system_prompt="test",
            )

            res = p.chat(messages=[{"role": "user", "content": "analyze"}], stream=False)
            assert res == "fallback success"
            assert p.is_pool_available() is True


class TestPromptCacheEfficiency:
    """Verify static-first prompt ordering and Anthropic ephemeral cache breakpoints."""

    def test_base_system_prompt_prefix_is_invariant_across_runtime_changes(self, monkeypatch):
        from agent.prompts import (
            build_runtime_context_block,
            build_static_system_prompt,
            build_system_prompt,
        )

        monkeypatch.setenv("TOTAL_CAPITAL", "200000")
        monkeypatch.setenv("DEFAULT_RISK_PCT", "2")
        monkeypatch.setenv("TRADING_MODE", "PAPER")
        p1 = build_system_prompt()

        monkeypatch.setenv("TOTAL_CAPITAL", "500000")
        monkeypatch.setenv("DEFAULT_RISK_PCT", "1")
        monkeypatch.setenv("TRADING_MODE", "LIVE")
        p2 = build_system_prompt()

        static_prefix = build_static_system_prompt()
        assert p1.startswith(static_prefix)
        assert p2.startswith(static_prefix)
        assert "## Runtime Session Context" in p1
        assert p1.index("## Format for Trade Recommendations") < p1.index(
            "## Runtime Session Context"
        )
        assert build_runtime_context_block() in p2

    def test_anthropic_cached_payload_marks_system_and_last_tool_without_mutation(self):
        from agent.core import AnthropicProvider

        raw_tools = [
            {"name": "t1", "description": "one", "input_schema": {}},
            {"name": "t2", "description": "two", "input_schema": {}},
        ]
        cached_sys, cached_tools = AnthropicProvider._build_anthropic_cached_payload(
            "Static instructions", raw_tools
        )

        assert cached_sys == [
            {"type": "text", "text": "Static instructions", "cache_control": {"type": "ephemeral"}}
        ]
        assert cached_tools is not None
        assert "cache_control" not in cached_tools[0]
        assert cached_tools[-1]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in raw_tools[-1]

    def test_observation_masking_preserves_recent_and_does_not_mutate(self):
        from agent.token_efficiency import mask_stale_tool_observations

        large_payload_1 = "X" * 600
        large_payload_2 = "Y" * 600
        large_payload_3 = "Z" * 600
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "go"},
            {"role": "tool", "tool_call_id": "1", "content": large_payload_1},
            {"role": "tool", "tool_call_id": "2", "content": large_payload_2},
            {"role": "tool", "tool_call_id": "3", "content": large_payload_3},
        ]
        masked = mask_stale_tool_observations(msgs, keep_recent_turns=2, max_chars=400)
        assert "[masked prior tool output: 600 chars omitted" in masked[2]["content"]
        assert masked[3]["content"] == large_payload_2
        assert masked[4]["content"] == large_payload_3
        # Original input remains untouched
        assert msgs[2]["content"] == large_payload_1

    def test_anthropic_observation_masking_and_cache_telemetry(self):
        from types import SimpleNamespace
        from agent.token_efficiency import (
            get_cache_telemetry_summary,
            mask_stale_tool_observations,
            record_prompt_cache_telemetry,
            reset_all,
        )

        reset_all()
        anth_msgs = [
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "A" * 500}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "B" * 500}],
            },
        ]
        masked = mask_stale_tool_observations(anth_msgs, keep_recent_turns=1, max_chars=200)
        assert "[masked prior tool output: 500 chars omitted]" in masked[0]["content"][0]["content"]
        assert masked[1]["content"][0]["content"] == "B" * 500

        fake_gem = SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=5000,
                cached_content_token_count=4200,
                candidates_token_count=300,
                thoughts_token_count=150,
            )
        )
        stats = record_prompt_cache_telemetry("gemini", "gemini-4-hydrogen", fake_gem)
        assert stats["cached_tokens"] == 4200
        assert stats["thought_tokens"] == 150
        summary = get_cache_telemetry_summary()
        assert summary["gemini:gemini-4-hydrogen"]["calls"] == 1
        reset_all()
        assert get_cache_telemetry_summary() == {}

    def test_council_templates_put_static_instructions_before_symbol(self):
        from agent.prompts import BULL_RESEARCHER_PROMPT, SYNTHESIS_PROMPT

        p_infy = BULL_RESEARCHER_PROMPT.format(
            symbol="INFY", exchange="NSE", analyst_data="shared-data"
        )
        p_tcs = BULL_RESEARCHER_PROMPT.format(
            symbol="TCS", exchange="NSE", analyst_data="shared-data"
        )
        marker = "## Target Security"
        assert p_infy.split(marker, 1)[0] == p_tcs.split(marker, 1)[0]
        assert SYNTHESIS_PROMPT.index("## Exact Output Format") < SYNTHESIS_PROMPT.index(
            "## Target Security"
        )

    def test_openai_and_anthropic_streaming_capture_cache_telemetry(self, monkeypatch):
        from types import SimpleNamespace
        from agent.core import AnthropicProvider, OpenAIProvider
        from agent.token_efficiency import get_cache_telemetry_summary, reset_all
        from agent.tools import ToolRegistry

        reset_all()
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        mock_oai_sdk = MagicMock()
        mock_oai_client = MagicMock()
        mock_oai_sdk.OpenAI.return_value = mock_oai_client

        chunk_delta = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    delta=SimpleNamespace(content="Hello", tool_calls=None),
                )
            ],
            usage=None,
        )
        chunk_usage = SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(
                prompt_tokens=2000,
                completion_tokens=50,
                prompt_tokens_details=SimpleNamespace(cached_tokens=1600),
            ),
        )
        mock_oai_client.chat.completions.create.return_value = [chunk_delta, chunk_usage]

        with patch.dict("sys.modules", {"openai": mock_oai_sdk}):
            oai = OpenAIProvider("gpt-4o", ToolRegistry(), "sys")
            text, tcs = oai._stream_round([{"role": "user", "content": "hi"}], tools=None)
            assert text == "Hello"
            assert tcs == []
            call_kw = mock_oai_client.chat.completions.create.call_args.kwargs
            assert call_kw.get("stream_options") == {"include_usage": True}

        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        mock_ant_sdk = MagicMock()
        mock_ant_client = MagicMock()
        mock_ant_sdk.Anthropic.return_value = mock_ant_client
        stream_ctx = MagicMock()
        stream_ctx.__enter__.return_value = stream_ctx
        stream_ctx.__exit__.return_value = False
        stream_ctx.__iter__.return_value = iter(
            [
                SimpleNamespace(
                    type="content_block_delta",
                    delta=SimpleNamespace(text="Hi"),
                )
            ]
        )
        stream_ctx.get_final_message.return_value = SimpleNamespace(
            usage=SimpleNamespace(
                input_tokens=300,
                cache_read_input_tokens=2400,
                cache_creation_input_tokens=0,
                output_tokens=40,
            )
        )
        mock_ant_client.messages.stream.return_value = stream_ctx

        with patch.dict("sys.modules", {"anthropic": mock_ant_sdk}):
            ant = AnthropicProvider("claude-sonnet-4-7", ToolRegistry(), "sys")
            text, tcs = ant._stream_round([{"role": "user", "content": "hi"}], tools=None)
            assert text == "Hi"
            assert tcs == []

        summary = get_cache_telemetry_summary()
        assert summary["openai:gpt-4o"]["cached_tokens"] == 1600
        assert summary["anthropic:claude-sonnet-4-7"]["cached_tokens"] == 2400
        reset_all()

    def test_check_token_efficiency_report_structure(self):
        from scripts.check_token_efficiency import collect_report

        report = collect_report()
        ws = report["antigravity_workspace"]
        llm = report["chanakya_llm_stack"]
        assert ws["agents_md_truncated"] is False
        assert ws["antigravityignore_present"] is True
        assert ws["hooks_present"] is True
        assert llm["static_prefix_pct"] > 80.0
        assert llm["core_tools_est_tokens"] < llm["all_tools_est_tokens"]
