"""Custom-provider reasoning_effort passthrough and reasoning_tokens accounting (OpenSpec P3 task 2.2).

Covers:
  - ``Usage.from_openai()`` extracts ``reasoning_tokens`` from ``completion_tokens_details``,
    ``output_tokens_details``, and top-level ``reasoning_tokens`` (objects and mappings).
  - ``normalize_usage()`` propagates ``reasoning_tokens`` from all three shapes AND from a
    transport-normalized ``Usage`` instance so ``note_response_reasoning_tokens`` /
    ``add_session_usage`` record non-zero reasoning tokens.
  - ``custom:*`` routes (``custom:ai-router``) retain configured ``reasoning_effort`` across both
    the registered ``CustomProfile`` path and the legacy/fallback path when profile lookup returns
    ``None``, and resolve ``unset_reasoning_default`` consistently.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.chat_completion_helpers import _build_chat_completions_kwargs
from agent.reasoning_params import ReasoningParamsMixin, unset_reasoning_default
from agent.transports.chat_completions import ChatCompletionsTransport
from agent.transports.types import Usage
from agent.turn_usage import add_session_usage, note_response_reasoning_tokens
from agent.usage_pricing import normalize_usage


class _DummyCustomAgent(ReasoningParamsMixin):
    def __init__(self, *, provider: str = "custom:ai-router", model: str = "cx/gpt-5.6-luna",
                 base_url: str = "http://192.168.100.110:20128/v1", reasoning_config=None):
        self.provider = provider
        self.model = model
        self.base_url = base_url
        self._base_url_lower = base_url.lower()
        self._base_url_hostname = "192.168.100.110"
        self.api_mode = "chat_completions"
        self.reasoning_config = reasoning_config
        self.max_tokens = None
        self._ollama_num_ctx = None
        self.openrouter_min_coding_score = None
        self.session_id = "sess_custom_1"
        self.providers_allowed = None
        self.providers_ignored = None
        self.providers_order = None
        self.provider_sort = None
        self.provider_require_parameters = None
        self.provider_data_collection = None
        self._transport = ChatCompletionsTransport()
        self.session_prompt_tokens = 0
        self.session_completion_tokens = 0
        self.session_total_tokens = 0
        self.session_input_tokens = 0
        self.session_output_tokens = 0
        self.session_cache_read_tokens = 0
        self.session_cache_write_tokens = 0
        self.session_reasoning_tokens = 0

    def _get_transport(self):
        return self._transport

    def _is_qwen_portal(self) -> bool:
        return False

    def _is_openrouter_url(self) -> bool:
        return False

    def _prepare_messages_for_non_vision_model(self, msgs):
        return list(msgs)

    def _max_tokens_param(self, value: int) -> dict:
        return {"max_tokens": value}

    def _resolved_api_call_timeout(self) -> float:
        return 60.0


class TestUsageFromOpenAIReasoningTokens:
    def test_extracts_from_completion_tokens_details_object(self):
        raw = SimpleNamespace(
            prompt_tokens=120,
            completion_tokens=80,
            total_tokens=200,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=55),
        )
        u = Usage.from_openai(raw)
        assert u.prompt_tokens == 120
        assert u.completion_tokens == 80
        assert u.total_tokens == 200
        assert u.reasoning_tokens == 55

    def test_extracts_from_output_tokens_details_object_and_dict(self):
        raw_obj = SimpleNamespace(
            prompt_tokens=40,
            completion_tokens=90,
            total_tokens=130,
            output_tokens_details=SimpleNamespace(reasoning_tokens=64),
        )
        assert Usage.from_openai(raw_obj).reasoning_tokens == 64

        raw_dict = {
            "prompt_tokens": 40,
            "completion_tokens": 90,
            "total_tokens": 130,
            "output_tokens_details": {"reasoning_tokens": 72},
        }
        assert Usage.from_openai(raw_dict).reasoning_tokens == 72

    def test_extracts_from_top_level_reasoning_tokens(self):
        raw = SimpleNamespace(prompt_tokens=10, completion_tokens=30, total_tokens=40, reasoning_tokens=19)
        assert Usage.from_openai(raw).reasoning_tokens == 19
        assert Usage.from_openai({"prompt_tokens": 10, "completion_tokens": 30, "reasoning_tokens": 21}).reasoning_tokens == 21

    def test_missing_or_zero_reasoning_tokens_defaults_to_zero(self):
        raw = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
        assert Usage.from_openai(raw).reasoning_tokens == 0


class TestNormalizeUsageAndSessionAccounting:
    def test_normalize_usage_reads_top_level_and_transport_usage(self):
        top_level = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150, "reasoning_tokens": 33}
        canon_top = normalize_usage(top_level, provider="custom:ai-router", api_mode="chat_completions")
        assert canon_top.reasoning_tokens == 33

        sdk_usage = SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=60,
            total_tokens=160,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=42),
        )
        transport_usage = Usage.from_openai(sdk_usage)
        canon_from_transport = normalize_usage(
            transport_usage, provider="custom:ai-router", api_mode="chat_completions"
        )
        assert canon_from_transport.reasoning_tokens == 42

    def test_note_and_add_session_usage_record_nonzero_reasoning_tokens(self):
        agent = _DummyCustomAgent()
        sdk_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop")],
            usage=SimpleNamespace(
                prompt_tokens=200,
                completion_tokens=90,
                total_tokens=290,
                completion_tokens_details=SimpleNamespace(reasoning_tokens=61),
            ),
        )
        norm_resp = agent._get_transport().normalize_response(sdk_resp)
        assert norm_resp.usage is not None
        assert norm_resp.usage.reasoning_tokens == 61

        note_response_reasoning_tokens(agent, norm_resp)
        assert agent._last_response_reasoning_tokens == 61

        canon = normalize_usage(norm_resp.usage, provider=agent.provider, api_mode=agent.api_mode)
        add_session_usage(agent, canon, prompt_tokens=200, completion_tokens=90, total_tokens=290)
        assert agent.session_reasoning_tokens == 61


class TestCustomProviderWireReasoningEffort:
    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
    def test_profile_path_preserves_reasoning_effort_for_custom_route(self, effort):
        agent = _DummyCustomAgent(reasoning_config={"enabled": True, "effort": effort})
        kwargs = _build_chat_completions_kwargs(
            agent,
            [{"role": "user", "content": "ping"}],
            tools_for_api=None,
            reasoning_config=agent.reasoning_config,
            request_overrides={},
            cache_scope_id=None,
        )
        assert kwargs.get("reasoning_effort") == effort

    def test_fallback_path_when_profile_lookup_returns_none_still_preserves_reasoning_effort(self, monkeypatch):
        import providers

        monkeypatch.setattr(providers, "get_provider_profile", lambda _name: None)
        monkeypatch.setattr(providers, "bundled_profile", lambda _name: None)
        agent = _DummyCustomAgent(
            provider="custom:ai-router",
            reasoning_config={"enabled": True, "effort": "high"},
        )
        kwargs = _build_chat_completions_kwargs(
            agent,
            [{"role": "user", "content": "ping"}],
            tools_for_api=None,
            reasoning_config=agent.reasoning_config,
            request_overrides={},
            cache_scope_id=None,
        )
        assert kwargs.get("reasoning_effort") == "high"
        assert unset_reasoning_default(agent) == {"enabled": True, "effort": "medium"}
