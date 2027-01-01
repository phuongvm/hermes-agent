"""A cron run that did no work or wrote no report is booked as a failure (#135544, #118367)."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cron import jobs as cron_jobs
from cron import scheduler as s


def _ensure_dateutil_relativedelta_for_standalone_proof() -> None:
    """Attach a sibling worktree's intact ``dateutil`` when primary ``.venv`` has an empty ``dateutil/`` dir."""
    if importlib.util.find_spec("dateutil.relativedelta") is not None:
        return
    import dateutil

    worktrees_dir = Path(__file__).resolve().parents[2].parent
    if not worktrees_dir.is_dir():
        return
    for candidate in worktrees_dir.glob("*/.venv/Lib/site-packages/dateutil/relativedelta.py"):
        pkg_dir = str(candidate.parent)
        if hasattr(dateutil, "__path__") and pkg_dir not in dateutil.__path__:
            dateutil.__path__.append(pkg_dir)
            cron_jobs._croniter_retry_at = 0.0
            return


_ensure_dateutil_relativedelta_for_standalone_proof()

_TERMINAL_DENIED = json.dumps({"output": "", "exit_code": -1, "status": "blocked",
                               "error": "BLOCKED: Command flagged as dangerous"})
_TERMINAL_GUARD = json.dumps({"output": "", "exit_code": 1, "status": "blocked",
                              "error": "Blocked: skill 'x' is locked"})


def _tally(*outcomes):
    """Run each (name, blocked, dispatched, result) through the real middleware tally."""
    from agent import turn_tool_tally
    agent, result = SimpleNamespace(), {"final_response": "done", "completed": True}
    turn_tool_tally.reset(agent)
    for name, blocked, dispatched, body in outcomes:
        turn_tool_tally.track_attempt(lambda _a, **_k: SimpleNamespace(
            blocked=blocked, dispatched=dispatched, result=body))(agent, function_name=name)
    turn_tool_tally.export(agent, result)
    return result


@pytest.mark.parametrize("outcomes, answer, refused", [
    ([("terminal", True, False, "policy says no")], "done", True),
    ([("terminal", False, True, _TERMINAL_DENIED)], "done", True),
    ([("terminal", False, True, _TERMINAL_GUARD)], "done", True),
    ([("terminal", False, False, "cached result")], "done", False),
    ([("terminal", True, False, "no"), ("read_file", False, True, "ok")], "done", False),
    ([("terminal", False, True, json.dumps({"output": "", "exit_code": 1, "error": None}))], "done", False),
    ([("kanban_block", False, True, json.dumps({"status": "blocked", "ok": True}))], "done", False),
    ([("terminal", True, False, "no")], "[CRON_FAILURE]\nchild failed", False),
    ([], "hello", False),
])
def test_only_an_all_refused_turn_fails_the_run(outcomes, answer, refused):
    result = {**_tally(*outcomes), "final_response": answer}
    if refused:
        with pytest.raises(RuntimeError, match="Every tool call in this run was refused before it ran"):
            s._final_response_from_result(result, "job", "Job", MagicMock())
    else:
        assert s._final_response_from_result(result, "job", "Job", MagicMock()) == answer


@pytest.mark.parametrize("answer, unfinished", [
    *((stub, True) for stub in ("🔍 **", "**", "📊 ##", "\n```\n")),
    *((ok, False) for ok in ("OK", "42", "½", "No changes", "変更なし", "Готово", "✅", "🔍", "👍🏽", "#️⃣", "—", "...", "{}", ":)",
                             "#", "***", "****", "---", "**Done**", "C#", "[SILENT]", "🔍 **Report")),
])
def test_an_answer_that_is_only_an_opened_markdown_mark_fails_the_run(answer, unfinished):
    """#118367: "🔍 **" was delivered as the report of a successful run."""
    result = {"final_response": answer, "completed": True}
    if unfinished:
        with pytest.raises(RuntimeError, match="stopped before writing its report"):
            s._final_response_from_result(result, "job", "Job", MagicMock())
    else:
        assert s._final_response_from_result(result, "job", "Job", MagicMock()) == answer


def test_a_refused_run_keeps_its_token_usage_in_the_audit_row(tmp_path, monkeypatch, cron_owner):
    """The refusal verdict fails the run after the model answered; the tokens it spent stay booked."""
    import run_agent
    from cron.jobs import create_job

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    refused = {**_tally(("terminal", True, False, "policy says no")),
               "prompt_tokens": 23, "completion_tokens": 7, "total_tokens": 30}

    class Agent:
        def __init__(self, *args, **kwargs):
            pass

        def run_conversation(self, *args, **kwargs):
            return refused

    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider",
                        lambda **kwargs: {"provider": "openai", "api_key": "fixture"})
    ok, _output, _final, error = s.run_job(create_job(prompt="tidy the repo", schedule="0 8 * * *"))
    assert not ok and "Every tool call in this run was refused" in error
    row = json.loads(s._usage_audit_path().read_text(encoding="utf-8-sig").splitlines()[-1])
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (23, 7, 30)
    assert row["error"] == error


def test_same_tool_failure_halt_raises_cron_failure_and_blocks_raw_prompt():
    result = {
        "final_response": (
            "I stopped retrying because I kept running skill_view 8 times without making progress. "
            "Tell me how you'd like to proceed."
        ),
        "completed": True,
        "turn_exit_reason": "guardrail_halt",
        "guardrail": {"action": "halt", "code": "same_tool_failure_halt", "tool_name": "skill_view", "count": 8},
    }
    with pytest.raises(RuntimeError) as exc_info:
        s._final_response_from_result(result, "d065fb100303", "D-39 hourly", MagicMock())
    msg = str(exc_info.value)
    assert msg.startswith("[CRON_FAILURE]")
    assert "same_tool_failure_halt" in msg
    assert "skill_view" in msg
    assert "I stopped retrying" not in msg
    assert "Tell me how you'd like to proceed" not in msg


def test_same_tool_failure_halt_performs_one_clean_retry_then_succeeds(tmp_path, monkeypatch, cron_owner):
    import run_agent

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []
    halted = {
        "final_response": "I stopped retrying because I kept running skill_view 8 times without making progress.",
        "completed": True,
        "turn_exit_reason": "guardrail_halt",
        "guardrail": {"action": "halt", "code": "same_tool_failure_halt", "tool_name": "skill_view", "count": 8},
    }
    recovered = {"final_response": "D-39 report OK", "completed": True}

    class Agent:
        def __init__(self, *args, **kwargs):
            self.session_id = kwargs.get("session_id", "s")

        def run_conversation(self, *args, **kwargs):
            calls.append(self.session_id)
            return halted if len(calls) == 1 else recovered

        def close(self):
            pass

    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider",
                        lambda **kwargs: {"provider": "openai", "api_key": "fixture"})
    job = {"id": "job-halt-ok", "name": "Halt Retry OK", "prompt": "check d39", "schedule": {"kind": "interval", "minutes": 60}}
    ok, _output, final, error = s.run_job(job)
    assert len(calls) == 2
    assert ok is True
    assert final == "D-39 report OK"
    assert error is None


def test_same_tool_failure_halt_fails_after_one_retry_without_leaking_prompt(tmp_path, monkeypatch, cron_owner):
    import run_agent

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []
    halted = {
        "final_response": "I stopped retrying because I kept running skill_view 8 times without making progress.",
        "completed": True,
        "turn_exit_reason": "guardrail_halt",
        "guardrail": {"action": "halt", "code": "same_tool_failure_halt", "tool_name": "skill_view", "count": 8},
    }

    class Agent:
        def __init__(self, *args, **kwargs):
            self.session_id = kwargs.get("session_id", "s")

        def run_conversation(self, *args, **kwargs):
            calls.append(self.session_id)
            return halted

        def close(self):
            pass

    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider",
                        lambda **kwargs: {"provider": "openai", "api_key": "fixture"})
    job = {"id": "job-halt-fail", "name": "Halt Retry Fail", "prompt": "check d39", "schedule": {"kind": "interval", "minutes": 60}}
    ok, _output, final, error = s.run_job(job)
    assert len(calls) == 2
    assert ok is False
    assert final == ""
    assert error is not None and "[CRON_FAILURE]" in error
    assert "I stopped retrying" not in error


def test_same_tool_failure_halt_isolates_retry_session_id_under_cron_owner_and_aggregates_tokens(
    tmp_path, monkeypatch, cron_owner
):
    import run_agent

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []
    halted = {
        "final_response": "I stopped retrying because I kept running skill_view 8 times without making progress.",
        "completed": True,
        "turn_exit_reason": "guardrail_halt",
        "guardrail": {"action": "halt", "code": "same_tool_failure_halt", "tool_name": "skill_view", "count": 8},
        "prompt_tokens": 100,
        "completion_tokens": 25,
        "total_tokens": 125,
    }
    recovered = {
        "final_response": "D-39 clean retry OK",
        "completed": True,
        "prompt_tokens": 60,
        "completion_tokens": 15,
        "total_tokens": 75,
    }

    class Agent:
        def __init__(self, *args, **kwargs):
            self.session_id = kwargs.get("session_id", "s")

        def run_conversation(self, *args, **kwargs):
            calls.append(self.session_id)
            return halted if len(calls) == 1 else recovered

        def close(self):
            pass

    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider",
                        lambda **kwargs: {"provider": "openai", "api_key": "fixture"})
    job = {
        "id": "job-halt-iso",
        "name": "Halt Isolated Retry",
        "prompt": "check d39",
        "schedule": {"kind": "interval", "minutes": 60},
    }
    ok, _output, final, error = s.run_job(job)
    assert ok is True
    assert final == "D-39 clean retry OK"
    assert error is None
    assert len(calls) == 2
    assert calls[0] != calls[1]
    assert calls[1] == f"{calls[0]}__retry1"
    row = json.loads(s._usage_audit_path().read_text(encoding="utf-8-sig").splitlines()[-1])
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (160, 40, 200)
