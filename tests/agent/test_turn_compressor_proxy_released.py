"""Regression tests for RCA-1: plugin host object released during turn_* compressor reads."""

from __future__ import annotations

import types
from unittest.mock import MagicMock, patch

from agent.error_classifier import ClassifiedError, FailoverReason
from agent.turn_api_error import handle_api_error
from agent.turn_response_intake import _fire_post_api_request_hook
from agent.turn_truncation import _prompt_filled_window
from agent.turn_usage import _compressor_getattr
from hermes_cli.plugin_host_wire import PluginHostUnavailable


class _ReleasedCompressorProxy:
    """Mimics a released plugin host object proxy raising LookupError / PluginHostUnavailable."""

    def __init__(self, exc: BaseException):
        object.__setattr__(self, "_exc", exc)

    def __getattr__(self, name: str):
        raise object.__getattribute__(self, "_exc")


def _make_stub_agent(compressor):
    agent = types.SimpleNamespace(
        context_compressor=compressor,
        provider="custom:ai-router",
        model="cb-gpt-luna",
        base_url="http://127.0.0.1:20128/v1",
        api_key="test-key",
        api_mode="chat_completions",
        log_prefix="[test] ",
        thinking_callback=None,
        session_id="sess-rca1",
        _extract_api_error_context=lambda err: {},
        _summarize_api_error=lambda err: str(err),
        _invoke_api_request_error_hook=lambda **kw: None,
        _touch_activity=lambda msg: None,
        _clean_error_message=lambda msg: msg,
        _api_response_payload_for_hook=lambda *a, **kw: {},
        _usage_summary_for_api_request_hook=lambda *a, **kw: {},
        _invoke_post_api_request_hook=lambda **kw: None,
    )
    return agent


def test_compressor_getattr_handles_attribute_lookup_and_plugin_host_unavailable():
    assert _compressor_getattr(None, "context_length", 200000) == 200000
    assert _compressor_getattr(
        _ReleasedCompressorProxy(LookupError("plugin host object released")),
        "context_length",
        200000,
    ) == 200000
    assert _compressor_getattr(
        _ReleasedCompressorProxy(PluginHostUnavailable("plugin host gone")),
        "context_length",
        200000,
    ) == 200000
    assert _compressor_getattr(
        _ReleasedCompressorProxy(AttributeError("no attr")),
        "context_length",
        200000,
    ) == 200000


def test_handle_api_error_survives_released_compressor_proxy():
    proxy = _ReleasedCompressorProxy(LookupError("plugin host object released"))
    agent = _make_stub_agent(proxy)
    seen_ctx = {}

    def _fake_classify(err, **kw):
        seen_ctx["context_length"] = kw["context_length"]
        return ClassifiedError(
            reason=FailoverReason.timeout,
            status_code=504,
            retryable=False,
            should_compress=False,
            should_rotate_credential=False,
            should_fallback=False,
        )

    fake_ce = types.SimpleNamespace(
        action="return",
        result={"final_response": "err", "failed": True, "completed": False},
        status_code=504,
        messages=[],
        active_system_prompt="",
        conversation_history=[],
        retry_count=1,
        max_retries=1,
        compression_attempts=0,
        is_rate_limited=False,
        wrapped_output_cap_budget=False,
        is_zai_coding_overload=False,
        provider_overflow_recovery_pending=False,
    )
    with patch("agent.turn_api_error.recover_before_classification", return_value=(False, "")), \
         patch("agent.turn_api_error.classify_api_error", side_effect=_fake_classify), \
         patch("agent.turn_api_error.recover_after_classification", return_value=(False, False)), \
         patch("agent.turn_api_error.log_api_error_attempt", return_value=("RuntimeError", "504", "p", "b", "m")), \
         patch("agent.turn_api_error.is_interrupt_requested", return_value=False), \
         patch("agent.turn_api_error.route_classified_error", return_value=fake_ce):
        verdict = handle_api_error(
            agent,
            api_error=RuntimeError("504 timeout"),
            _retry=MagicMock(),
            thinking_spinner=None,
            messages=[],
            api_messages=[],
            api_kwargs={},
            system_message=None,
            active_system_prompt="",
            conversation_history=[],
            approx_tokens=100,
            retry_count=0,
            max_retries=1,
            compression_attempts=0,
            max_compression_attempts=1,
            api_call_count=1,
            api_request_id="req-1",
            api_start_time=0.0,
            effective_task_id="task-1",
            turn_id="turn-1",
        )
    assert verdict.action == "return"
    assert seen_ctx["context_length"] == 200000


def test_turn_truncation_and_intake_survive_released_compressor_proxy():
    proxy = _ReleasedCompressorProxy(PluginHostUnavailable("plugin host unavailable"))
    agent = _make_stub_agent(proxy)
    resp = types.SimpleNamespace(usage=types.SimpleNamespace(prompt_tokens=500), model="cb-gpt-luna")
    assert _prompt_filled_window(agent, resp) is None
    msg = types.SimpleNamespace(content="ok", tool_calls=[])
    _fire_post_api_request_hook(
        agent,
        resp,
        msg,
        "stop",
        api_messages=[],
        api_call_count=1,
        api_duration=0.1,
        api_start_time=0.0,
        api_request_id="req-1",
        effective_task_id="task-1",
        turn_id="turn-1",
    )
