"""Regression tests for iteration-limit exit normalization (#61631)."""

from types import SimpleNamespace
from unittest.mock import ANY, MagicMock

import pytest

from agent.turn_finalizer import finalize_turn
from gateway.session_results import prepare_result


class _LimitAgent:
    def __init__(
        self,
        *,
        max_iterations=60,
        budget_remaining=0,
        completion_explainer=False,
    ):
        self.max_iterations = max_iterations
        self.iteration_budget = SimpleNamespace(
            remaining=budget_remaining, used=max_iterations, max_total=max_iterations
        )
        self.quiet_mode = True
        self.model = "test-model"
        self.provider = "test-provider"
        self.base_url = ""
        self.session_id = "sess-test"
        self.context_compressor = SimpleNamespace(last_prompt_tokens=0)
        self.session_input_tokens = 0
        self.session_output_tokens = 0
        self.session_cache_read_tokens = 0
        self.session_cache_write_tokens = 0
        self.session_reasoning_tokens = 0
        self.session_prompt_tokens = 0
        self.session_completion_tokens = 0
        self.session_total_tokens = 0
        self.session_estimated_cost_usd = 0
        self.session_cost_status = "unknown"
        self.session_cost_source = "test"
        self._tool_guardrail_halt_decision = None
        self._interrupt_message = None
        self._response_was_previewed = False
        self._skill_nudge_interval = 0
        self._iters_since_skill = 0
        self.valid_tool_names = []
        self.persisted_messages = None
        self._handle_max_iterations_called = False
        self._completion_explainer = completion_explainer

    def _handle_max_iterations(self, messages, api_call_count, **_turn):
        self._handle_max_iterations_called = True
        return "summary from extra call"

    def _fire_turn_finishing(self):
        pass

    def _emit_status(self, *_args, **_kwargs):
        pass

    def _safe_print(self, *_args, **_kwargs):
        pass

    def _save_trajectory(self, *_args, **_kwargs):
        pass

    def _cleanup_task_resources(self, *_args, **_kwargs):
        pass

    def _drop_trailing_empty_response_scaffolding(self, messages):
        pass

    def _persist_session(self, messages, conversation_history):
        self.persisted_messages = list(messages)


    def _turn_completion_explainer_enabled(self):
        return self._completion_explainer

    def _format_turn_completion_explanation(self, _reason):
        return "iteration-limit explanation"

    def _drain_pending_steer(self):
        return None

    def clear_interrupt(self):
        pass

    def _sync_external_memory_for_turn(self, **_kwargs):
        pass


def _finalize(
    agent,
    *,
    final_response,
    exit_reason,
    api_call_count=60,
    pending_verification_response=None,
):
    return finalize_turn(
        agent,
        final_response=final_response,
        api_call_count=api_call_count,
        interrupted=False,
        failed=False,
        messages=[{"role": "user", "content": "task"}],
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn",
        user_message="task",
        original_user_message="task",
        _should_review_memory=False,
        _turn_exit_reason=exit_reason,
        _pending_verification_response=pending_verification_response,
    )
















@pytest.mark.parametrize(
    ("exit_reason", "interrupted", "failed"),
    [
        ("interrupted_by_user", True, False),
        ("all_retries_exhausted_no_response", False, False),
        ("provider_failure", False, True),
    ],
)
def test_pending_response_does_not_mask_later_terminal_exit(
    monkeypatch, exit_reason, interrupted, failed
):
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    agent = _LimitAgent()

    result = finalize_turn(
        agent,
        final_response=None,
        api_call_count=60,
        interrupted=interrupted,
        failed=failed,
        messages=[{"role": "user", "content": "task"}],
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn",
        user_message="task",
        original_user_message="task",
        _should_review_memory=False,
        _turn_exit_reason=exit_reason,
        _pending_verification_response="stale premature report",
    )

    assert result["final_response"] is None
    assert result["turn_exit_reason"] == exit_reason
    assert result["completed"] is False
    assert agent._handle_max_iterations_called is False


def test_pending_response_records_kanban_timeout(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    monkeypatch.setenv("HERMES_KANBAN_TASK", "task-123")
    record = MagicMock(name="record_task_failure")
    conn = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr("hermes_cli.kanban_db_connect.connect", lambda: conn)
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch._record_task_failure", record)
    agent = _LimitAgent()

    result = _finalize(
        agent,
        final_response=None,
        exit_reason="unknown",
        pending_verification_response="composed report",
    )

    assert result["turn_exit_reason"] == "max_iterations_reached(60/60)"
    record.assert_called_once_with(
        conn,
        "task-123",
        error=ANY,
        outcome="timed_out",
        release_claim=True,
        end_run=True,
        event_payload_extra={"budget_used": 60, "budget_max": 60},
    )


def test_published_pending_candidate_is_not_duplicated_by_finalizer(monkeypatch):
    """When budget exhaustion preserves a verification candidate that is
    already the tail assistant message, the finalizer must NOT append a
    duplicate. The content-comparison guard prevents this. (#65919 §7)
    """
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    agent = _LimitAgent()
    report = "the composed report"

    result = finalize_turn(
        agent,
        final_response=report,
        api_call_count=60,
        interrupted=False,
        failed=False,
        # The candidate is already in messages as the tail assistant.
        messages=[
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": report},
        ],
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn",
        user_message="task",
        original_user_message="task",
        _should_review_memory=False,
        _turn_exit_reason="unknown",
        _pending_verification_response=report,
    )

    # The tail assistant already matches final_response — no duplicate appended.
    roles = [m["role"] for m in result["messages"]]
    assert roles == ["user", "assistant"]
    # Persisted messages should also have no duplicate.
    assert agent.persisted_messages is not None
    persisted_roles = [m["role"] for m in agent.persisted_messages]
    assert persisted_roles == ["user", "assistant"]


def test_bounded_fallback_records_kanban_failure_when_interrupted(monkeypatch):
    """When budget is exhausted and the turn was interrupted,
    ``finalize_turn`` must still record a terminal kanban failure via
    the bounded fallback path (#87096).
    """
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    monkeypatch.setenv("HERMES_KANBAN_TASK", "task-456")
    record = MagicMock(name="record_task_failure")
    conn = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr("hermes_cli.kanban_db_connect.connect", lambda: conn)
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch._record_task_failure", record)
    agent = _LimitAgent()

    # Budget exhausted (60/60), interrupted, no fallback-eligible exit_reason
    finalize_turn(
        agent,
        final_response=None,
        api_call_count=60,
        interrupted=True,
        failed=False,
        messages=[{"role": "user", "content": "task"}],
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn",
        user_message="task",
        original_user_message="task",
        _should_review_memory=False,
        _turn_exit_reason="interrupted_by_user",
    )

    # The bounded fallback must fire even though interrupted=True
    # makes budget_fallback_eligible=False.
    record.assert_called_once()
    args, kwargs = record.call_args
    assert args[1] == "task-456"
    assert kwargs["outcome"] == "timed_out"
    assert kwargs["release_claim"] is True
    assert kwargs["end_run"] is True
    assert kwargs["event_payload_extra"]["budget_used"] == 60
    assert kwargs["event_payload_extra"]["budget_max"] == 60


def test_bounded_fallback_records_kanban_failure_when_failed(monkeypatch):
    """When budget is exhausted and the turn failed,
    the bounded fallback must still record a terminal kanban failure (#87096).
    """
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    monkeypatch.setenv("HERMES_KANBAN_TASK", "task-789")
    record = MagicMock(name="record_task_failure")
    conn = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr("hermes_cli.kanban_db_connect.connect", lambda: conn)
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch._record_task_failure", record)
    agent = _LimitAgent()

    finalize_turn(
        agent,
        final_response=None,
        api_call_count=60,
        interrupted=False,
        failed=True,
        messages=[{"role": "user", "content": "task"}],
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn",
        user_message="task",
        original_user_message="task",
        _should_review_memory=False,
        _turn_exit_reason="provider_failure",
    )

    record.assert_called_once()
    args, kwargs = record.call_args
    assert args[1] == "task-789"
    assert kwargs["outcome"] == "timed_out"


def test_bounded_fallback_does_not_fire_without_kanban_task(monkeypatch):
    """When budget is exhausted and interrupted but no kanban task is
    active, the bounded fallback must NOT fire (#87096).
    """
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    record = MagicMock(name="record_task_failure")
    conn = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr("hermes_cli.kanban_db_connect.connect", lambda: conn)
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch._record_task_failure", record)
    agent = _LimitAgent()

    finalize_turn(
        agent,
        final_response=None,
        api_call_count=60,
        interrupted=True,
        failed=False,
        messages=[{"role": "user", "content": "task"}],
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn",
        user_message="task",
        original_user_message="task",
        _should_review_memory=False,
        _turn_exit_reason="interrupted_by_user",
    )

    record.assert_not_called()


def test_bounded_fallback_does_not_fire_when_budget_not_exhausted(monkeypatch):
    """When budget is NOT exhausted but turn is interrupted and a kanban
    task is active, the bounded fallback must NOT fire (#87096).
    """
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    monkeypatch.setenv("HERMES_KANBAN_TASK", "task-999")
    record = MagicMock(name="record_task_failure")
    conn = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr("hermes_cli.kanban_db_connect.connect", lambda: conn)
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch._record_task_failure", record)
    agent = _LimitAgent(budget_remaining=60)

    # api_call_count=10, max_iterations=60 — budget NOT exhausted
    finalize_turn(
        agent,
        final_response=None,
        api_call_count=10,
        interrupted=True,
        failed=False,
        messages=[{"role": "user", "content": "task"}],
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn",
        user_message="task",
        original_user_message="task",
        _should_review_memory=False,
        _turn_exit_reason="interrupted_by_user",
    )

    record.assert_not_called()


@pytest.mark.parametrize("scope", ["child", "non-owner"])
def test_budget_exhausted_child_does_not_record_parent_kanban_timeout(monkeypatch, scope):
    """An in-process delegate_task child (or cron run) inherits ``HERMES_KANBAN_TASK`` from
    the dispatcher worker; exhausting ITS budget must not record ``timed_out`` against the
    parent's task or release the parent's claim (#112817)."""
    from agent.delegation_context import delegated_child_context, non_dispatcher_owned_context

    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_parent")
    record = MagicMock(name="record_task_failure")
    conn = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr("hermes_cli.kanban_db_connect.connect", lambda: conn)
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch._record_task_failure", record)
    agent = _LimitAgent()

    ctx = delegated_child_context if scope == "child" else non_dispatcher_owned_context
    with ctx():
        finalize_turn(
            agent,
            final_response=None,
            api_call_count=60,
            interrupted=True,
            failed=False,
            messages=[{"role": "user", "content": "task"}],
            conversation_history=[],
            effective_task_id="task",
            turn_id="turn",
            user_message="task",
            original_user_message="task",
            _should_review_memory=False,
            _turn_exit_reason="interrupted_by_user",
        )

    record.assert_not_called()


def test_finalize_turn_starts_the_title_upgrade_the_prologue_held_back():
    """#117296: the turn prologue leaves a same-endpoint title upgrade unstarted on the agent; the finalizer
    is the only place that may start it, and only once the model request is done."""
    import threading

    ran = threading.Event()
    agent = _LimitAgent()
    agent._deferred_title_upgrade = threading.Thread(target=ran.set, daemon=True)
    _finalize(agent, final_response="done", exit_reason="text_response(1)", api_call_count=1)
    assert ran.wait(timeout=5), "deferred title upgrade never started"
    assert agent._deferred_title_upgrade is None


def test_exhausted_retries_preserves_invalid_params_without_breaking_no_reply_copy(monkeypatch):
    from agent.subagents.progress import TYPED_ROOT_CAUSE_REASONS
    from agent.turn_finalizer import classify_typed_root_cause
    from agent.turn_iteration_prep import apply_retry_restarts
    from agent.turn_retry_state import TurnRetryState

    assert TYPED_ROOT_CAUSE_REASONS == frozenset({"invalid_params"})
    assert classify_typed_root_cause("Error code: 503 - upstream combo overloaded") is None

    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    no_reply_copy = "⚠️ No reply: the model provider didn't answer after all retries. Send /retry, or switch models with /model."

    def _make_explaining_agent():
        ag = _LimitAgent(completion_explainer=True)
        ag.diagnostics = []
        ag._emit_diagnostic_status = lambda msg: ag.diagnostics.append(str(msg))
        ag._format_turn_completion_explanation = lambda reason, *_a, **_kw: (
            no_reply_copy if reason == "all_retries_exhausted_no_response" else "iteration-limit explanation"
        )
        return ag

    # 1. invalid_params across apply_retry_restarts -> _finalize must NOT collapse into server_error / generic No reply.
    restart_params_agent = _make_explaining_agent()
    restart_bad_params = RuntimeError("invalid_params: unknown field 'foo'")
    restart_bad_params.code = "invalid_params"
    restart_params_agent._last_api_error = restart_bad_params
    verdict = apply_retry_restarts(
        restart_params_agent,
        _retry=TurnRetryState(),
        response=None,
        interrupted=False,
        messages=[{"role": "user", "content": "review"}],
        conversation_history=[],
        user_message="review",
        api_kwargs={},
        current_turn_user_idx=0,
        final_response=None,
        retry_count=3,
        max_retries=3,
        api_call_count=3,
        restart_count=0,
        length_continue_retries=0,
        _preflight_compression_blocked=False,
        _turn_exit_reason="unknown",
    )
    assert verdict.action == "break"
    assert any("invalid_params" in d and "unknown field 'foo'" in d for d in restart_params_agent.diagnostics)
    assert not any("didn't answer after all retries" in d for d in restart_params_agent.diagnostics)

    restart_params_result = _finalize(
        restart_params_agent, final_response=None, exit_reason=verdict._turn_exit_reason, api_call_count=3
    )
    assert restart_params_result["failed"] is True
    assert restart_params_result["failure_reason"] == "invalid_params"
    assert restart_params_result["failure_retryable"] is False
    assert "unknown field 'foo'" in restart_params_result["error"]
    assert "didn't answer after all retries" not in restart_params_result["error"]
    assert "didn't answer after all retries" not in restart_params_result["final_response"]

    # 2. Direct _finalize with invalid_params preserves typed failure_reason='invalid_params' and root cause.
    params_agent = _make_explaining_agent()
    bad_params_exc = RuntimeError("invalid_params: unknown field 'foo'")
    bad_params_exc.code = "invalid_params"
    params_agent._last_api_error = bad_params_exc
    params_result = _finalize(
        params_agent, final_response=None, exit_reason="all_retries_exhausted_no_response", api_call_count=1
    )
    assert params_result["failed"] is True
    assert params_result["failure_reason"] == "invalid_params"
    assert params_result["failure_retryable"] is False
    assert "unknown field 'foo'" in params_result["error"]

    # 3. Genuine no-reply transport exhaustion keeps its exact server_error + No reply copy.
    quiet_agent = _make_explaining_agent()
    quiet_result = _finalize(
        quiet_agent, final_response=None, exit_reason="all_retries_exhausted_no_response", api_call_count=3
    )
    assert quiet_result["failed"] is True
    assert quiet_result["failure_reason"] == "server_error"
    assert quiet_result["final_response"] == no_reply_copy
    assert quiet_result["error"] == no_reply_copy


def test_stale_typed_error_state_does_not_flip_completed_or_advisory_turn_to_failed(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])

    def _make_invalid_params_error():
        exc = RuntimeError("invalid_params: unknown field 'foo'")
        exc.code = "invalid_params"
        return exc

    # 1. Stale _last_api_error on a succeeded turn must NOT mark the turn failed.
    ok_agent = _LimitAgent()
    ok_agent._last_api_error = _make_invalid_params_error()
    ok_result = _finalize(ok_agent, final_response="done", exit_reason="text_response(1)", api_call_count=1)
    assert ok_result["failed"] is False
    assert ok_result["completed"] is True
    assert ok_result["final_response"] == "done"
    assert "failure_reason" not in ok_result
    assert "error" not in ok_result

    # 2. Stale _retry_status_buffer on a succeeded turn must NOT mark the turn failed.
    buf_agent = _LimitAgent()
    buf_agent._retry_status_buffer = [
        ("status", "retry 1/3 failed: invalid_params: unknown field 'foo'")
    ]
    buf_result = _finalize(buf_agent, final_response="done", exit_reason="text_response(1)", api_call_count=1)
    assert buf_result["failed"] is False
    assert buf_result["completed"] is True
    assert buf_result["final_response"] == "done"
    assert "failure_reason" not in buf_result
    assert "error" not in buf_result

    # 3. Advisory non-failing exit (fails_turn=False) keeps failed=False and its own advisory code.
    adv_agent = _LimitAgent()
    adv_agent._last_api_error = _make_invalid_params_error()
    adv_result = _finalize(adv_agent, final_response=None, exit_reason="empty_response_exhausted", api_call_count=3)
    assert adv_result["failed"] is False
    assert adv_result["failure_reason"] == "empty_response"


class _ExplainingAgent(_LimitAgent):
    def _format_turn_completion_explanation(self, _reason, *_args, **_kwargs):
        return "Hermes stopped this turn."


@pytest.mark.parametrize(("exit_reason", "final_response"), [
    ("redirect_restart_limit_exceeded", ""),
    ("rebuilt_restart_limit_exceeded", None),
    ("empty_response_exhausted", "(empty)"),
    ("local_processing_error(KeyError: 'x')", "Hermes hit an internal error while processing the reply."),
    ("guardrail_halt", "Hermes stopped the tool loop: read_file kept failing."),
])
def test_hermes_stop_notice_at_the_cap_is_not_a_kept_answer(monkeypatch, exit_reason, final_response):
    """#179342: a Hermes-authored stop notice must never settle as ``partial`` model text."""
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    agent = _ExplainingAgent(completion_explainer=True)

    result = _finalize(agent, final_response=final_response, exit_reason=exit_reason)

    assert result["final_response"]
    assert result["completed"] is False
    assert result["answer_kept"] is False
    _outcome, stored = prepare_result({"payload": {}}, result["final_response"], "completed", {"result": result})
    assert _outcome == "failed"
    assert not stored["result"].get("partial")


def test_model_text_at_the_cap_still_reads_as_kept(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    agent = _ExplainingAgent(completion_explainer=True)

    result = _finalize(agent, final_response="Here is what I found so far.", exit_reason="rebuilt_restart_limit_exceeded")

    assert "answer_kept" not in result
    _outcome, stored = prepare_result({"payload": {}}, result["final_response"], "completed", {"result": result})
    assert stored["result"].get("partial") is True
