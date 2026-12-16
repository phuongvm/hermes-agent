"""Regression tests for P-04b: TurnFacadeMixin must skip Kanban task-start identity
mutations inside fenced delegate_task child contexts without weakening kanban_db's
write_txn fence or suppressing genuine DB errors on unfenced turns.
"""

from __future__ import annotations

import logging
import threading

import pytest

from agent.delegation_context import (
    DELEGATED_CHILD_ENV_MARKER,
    delegated_child_context,
)
from agent.turn_facade import TurnFacadeMixin
from hermes_cli import kanban_db as kb


class _DummyAgent(TurnFacadeMixin):
    def __init__(self, session_id: str = "sess-p04b"):
        self._session_db = None
        self.session_id = session_id
        self.platform = "subagent"
        self.model = "test-model"
        self.provider = "test-provider"
        self._persist_disabled = True
        self._interrupt_requested = False
        self._interrupt_message = None
        self._execution_thread_id = None
        self._session_turn_lease_refresh_interval = 60.0
        self._lock = threading.Lock()

    def _conversation_root_id(self) -> str:
        return self.session_id

    def _emit_status(self, msg: str) -> None:
        pass

    def _emit_warning(self, msg: str) -> None:
        pass

    def _touch_activity(self, *args, **kwargs) -> None:
        pass

    def _liveness_activity_lock(self) -> threading.Lock:
        return self._lock

    def _reset_activity_labels_after_turn(self) -> None:
        pass


@pytest.fixture
def isolated_kanban(tmp_path, monkeypatch):
    home = tmp_path / "hermes_home"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv(DELEGATED_CHILD_ENV_MARKER, raising=False)
    kb.init_db()
    assert kb.kanban_db_path().is_file()
    monkeypatch.setattr(
        "agent.conversation_loop.run_conversation",
        lambda self_agent, user_message, *args, **kwargs: {
            "final_response": "ok",
            "messages": [],
        },
    )
    return home


def test_fenced_in_process_delegate_child_emits_zero_identity_event_warnings(
    isolated_kanban, caplog
):
    """In-process delegate_task child turns must not attempt Kanban DB writes or log
    'Could not record task-start identity event' warnings, while kanban_db's own fence
    still rejects direct mutations."""
    agent = _DummyAgent()
    with caplog.at_level(logging.WARNING, logger="run_agent"):
        with delegated_child_context("child-sess-1"):
            # Direct Kanban DB mutation inside child context still fails closed.
            with pytest.raises(PermissionError, match="delegate_task child contexts"):
                kb.record_task_identity_event("task_any", {"effective_model": "m"}, "task_start")

            result = agent.run_conversation("hello from child", task_id="subtask_1")

    assert result["final_response"] == "ok"
    warnings = [
        rec.getMessage()
        for rec in caplog.records
        if "Could not record task-start identity event" in rec.getMessage()
    ]
    assert warnings == []


def test_fenced_subprocess_env_marker_skips_fenced_board_but_allows_unfenced_scratch_home(
    isolated_kanban, tmp_path, monkeypatch, caplog
):
    """A spawned descendant carrying HERMES_DELEGATED_CHILD_CONTEXT skips task_start
    writes against the fenced parent Kanban root, while a scratch HERMES_HOME outside
    the fenced root remains writable."""
    fenced_root = str(kb.kanban_home())
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, fenced_root)

    agent = _DummyAgent()
    with caplog.at_level(logging.WARNING, logger="run_agent"):
        agent.run_conversation("hello from fenced subprocess", task_id="subtask_2")

    warnings = [
        rec.getMessage()
        for rec in caplog.records
        if "Could not record task-start identity event" in rec.getMessage()
    ]
    assert warnings == []

    # Now point HERMES_HOME at an unfenced scratch root while keeping the parent fence marker.
    scratch_home = tmp_path / "scratch_hermes_home"
    scratch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(scratch_home))
    kb.init_db()

    recorded: list[tuple[str, dict, str]] = []
    monkeypatch.setattr(
        "hermes_cli.kanban_db.record_task_identity_event",
        lambda task_id, identity, event_type: recorded.append((task_id, identity, event_type)) or True,
    )
    agent.run_conversation("hello from scratch repro", task_id="scratch_task_1")
    assert len(recorded) == 1
    assert recorded[0][0] == "scratch_task_1"
    assert recorded[0][2] == "task_start"


def test_unfenced_turn_records_task_start_and_logs_unexpected_db_errors(
    isolated_kanban, monkeypatch, caplog
):
    """Top-level unfenced turns still invoke record_task_identity_event, and genuine
    unexpected errors still surface at WARNING."""
    calls: list[tuple[str, dict, str]] = []

    def _spy(task_id: str, identity: dict, event_type: str) -> bool:
        calls.append((task_id, identity, event_type))
        return True

    monkeypatch.setattr("hermes_cli.kanban_db.record_task_identity_event", _spy)
    agent = _DummyAgent(session_id="top-level-sess")
    agent.platform = "cli"
    agent.run_conversation("top-level turn", task_id="kanban_task_42")

    assert len(calls) == 1
    assert calls[0][0] == "kanban_task_42"
    assert calls[0][1]["requested_model"] == "test-model"
    assert calls[0][2] == "task_start"

    def _boom(task_id: str, identity: dict, event_type: str) -> bool:
        raise RuntimeError("simulated sqlite disk I/O error")

    monkeypatch.setattr("hermes_cli.kanban_db.record_task_identity_event", _boom)
    with caplog.at_level(logging.WARNING, logger="run_agent"):
        agent.run_conversation("top-level turn with broken db", task_id="kanban_task_43")

    warnings = [
        rec.getMessage()
        for rec in caplog.records
        if "Could not record task-start identity event" in rec.getMessage()
    ]
    assert len(warnings) == 1
    assert "simulated sqlite disk I/O error" in warnings[0]
