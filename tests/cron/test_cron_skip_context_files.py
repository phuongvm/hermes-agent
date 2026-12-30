"""P1: headless cron jobs skip workspace context files (AGENTS.md) unless explicitly opted in.

A cron job with a ``workdir`` used to construct its agent with ``skip_context_files=False``,
so every single-purpose run injected the workspace ``AGENTS.md`` chain (a multi-file boot
loop) into its system prompt. Context files now load only when the job definition sets
``load_context_files: true`` AND has a ``workdir``; ``SOUL.md`` identity always loads.
"""

from __future__ import annotations

import pytest

import cron.scheduler as sched
from cron.job_definition import JOB_DEFINITION_FIELDS
from cron.jobs import create_job, get_job, update_job

AGENTS_MARKER = "P1-WORKSPACE-AGENTS-MD-BOOT-LOOP-MARKER"


@pytest.fixture
def workspace(tmp_path):
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    (workdir / "AGENTS.md").write_text(f"# {AGENTS_MARKER}\n\nRead 9 rule files first.\n", encoding="utf-8")
    return workdir


def _construct_agent_kwargs(monkeypatch, job: dict, workdir) -> dict:
    """Build the cron agent through the real ``_construct_cron_agent`` seam; capture AIAgent kwargs."""
    captured: dict = {}

    class FakeAIAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(sched, "_resolve_cron_enabled_toolsets", lambda job, cfg: None)
    monkeypatch.setattr(sched, "_resolve_cron_disabled_toolsets", lambda cfg: None)
    sched._construct_cron_agent(
        FakeAIAgent, job, {}, sched._CronAgentSetup(model="test-model"),
        workdir=str(workdir) if workdir else None, session_id="cron_p1_test", session_db=None,
    )
    return captured


def _injected_project_context(agent_kwargs: dict, workdir) -> str:
    """The project context the agent's prompt builder would inject for these kwargs."""
    if agent_kwargs["skip_context_files"]:
        return ""
    from agent.prompt_builder import build_context_files_prompt
    return build_context_files_prompt(cwd=str(workdir), skip_soul=True)


def test_precondition_prompt_builder_injects_workspace_agents_md(workspace):
    """Guards the other tests against passing vacuously: unskipped, this workdir DOES inject AGENTS.md."""
    from agent.prompt_builder import build_context_files_prompt
    assert AGENTS_MARKER in build_context_files_prompt(cwd=str(workspace), skip_soul=True)


def test_workdir_job_skips_workspace_context_files_by_default(monkeypatch, workspace):
    job = {"id": "p1-default", "name": "p1-default", "workdir": str(workspace)}

    kwargs = _construct_agent_kwargs(monkeypatch, job, workspace)

    assert kwargs["skip_context_files"] is True
    assert kwargs["load_soul_identity"] is True
    assert AGENTS_MARKER not in _injected_project_context(kwargs, workspace)


def test_workdir_job_with_explicit_false_skips_context_files(monkeypatch, workspace):
    job = {"id": "p1-false", "workdir": str(workspace), "load_context_files": False}

    kwargs = _construct_agent_kwargs(monkeypatch, job, workspace)

    assert kwargs["skip_context_files"] is True
    assert kwargs["load_soul_identity"] is True


def test_opt_in_with_workdir_loads_workspace_context_files(monkeypatch, workspace):
    job = {"id": "p1-opt-in", "workdir": str(workspace), "load_context_files": True}

    kwargs = _construct_agent_kwargs(monkeypatch, job, workspace)

    assert kwargs["skip_context_files"] is False
    assert kwargs["load_soul_identity"] is True
    assert AGENTS_MARKER in _injected_project_context(kwargs, workspace)


def test_opt_in_without_workdir_still_skips_context_files(monkeypatch):
    job = {"id": "p1-no-workdir", "workdir": None, "load_context_files": True}

    kwargs = _construct_agent_kwargs(monkeypatch, job, None)

    assert kwargs["skip_context_files"] is True
    assert kwargs["load_soul_identity"] is True


def test_load_context_files_is_an_authored_job_definition_field():
    assert "load_context_files" in JOB_DEFINITION_FIELDS


def test_create_job_persists_opt_in_and_omits_unset_flag(hermes_home, workspace):
    opted_in = create_job(prompt="digest", schedule="30m", workdir=str(workspace), load_context_files=1)
    default = create_job(prompt="digest", schedule="30m", workdir=str(workspace))

    assert opted_in["load_context_files"] is True
    assert get_job(opted_in["id"])["load_context_files"] is True
    # Unset stays absent so pre-feature job records remain byte-identical.
    assert "load_context_files" not in default
    assert "load_context_files" not in get_job(default["id"])


def test_update_job_normalizes_load_context_files_to_bool(hermes_home, workspace):
    job = create_job(prompt="digest", schedule="30m", workdir=str(workspace))

    assert update_job(job["id"], {"load_context_files": "yes"})["load_context_files"] is True
    assert update_job(job["id"], {"load_context_files": 0})["load_context_files"] is False
    assert update_job(job["id"], {"load_context_files": None})["load_context_files"] is None
