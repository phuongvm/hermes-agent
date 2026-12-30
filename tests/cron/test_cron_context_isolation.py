"""Cron workspace-context isolation (OpenSpec P3 task 1.1).

A cron job with a ``workdir`` must NOT inherit interactive workspace context (``AGENTS.md``,
``skills.auto_load``) unless it explicitly opts in with ``include_workspace_context: true``.
SOUL.md identity (``load_soul_identity=True``) and explicit ``job["skills"]`` stay intact.
"""

from __future__ import annotations

import pytest


@pytest.fixture()
def tmp_cron_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")
    return tmp_path


def _construct(monkeypatch, job: dict, *, workdir):
    import cron.scheduler as sched

    monkeypatch.setattr(sched, "_resolve_cron_enabled_toolsets", lambda job, cfg: None)
    monkeypatch.setattr(sched, "_resolve_cron_disabled_toolsets", lambda cfg: None)
    captured: dict = {}

    class FakeAIAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    sched._construct_cron_agent(
        FakeAIAgent, job, {}, sched._CronAgentSetup(model="test-model"),
        workdir=workdir, session_id="cron_test", session_db=None,
    )
    return captured


class TestConstructCronAgentContextIsolation:
    def test_workdir_without_opt_in_skips_workspace_context(self, monkeypatch, tmp_path):
        job = {"id": "j1", "name": "iso", "workdir": str(tmp_path), "skills": ["daily-ops-triage"]}
        kwargs = _construct(monkeypatch, job, workdir=str(tmp_path))
        assert kwargs["skip_context_files"] is True
        assert kwargs["include_workspace_context"] is False
        assert kwargs["load_soul_identity"] is True
        assert kwargs["platform"] == "cron"
        # explicit job skills are untouched by the isolation default
        assert job["skills"] == ["daily-ops-triage"]

    def test_no_workdir_without_opt_in_skips_workspace_context(self, monkeypatch):
        kwargs = _construct(monkeypatch, {"id": "j2", "name": "iso"}, workdir=None)
        assert kwargs["skip_context_files"] is True
        assert kwargs["include_workspace_context"] is False
        assert kwargs["load_soul_identity"] is True

    def test_explicit_opt_in_restores_workspace_context(self, monkeypatch, tmp_path):
        job = {"id": "j3", "name": "ctx", "workdir": str(tmp_path), "include_workspace_context": True}
        kwargs = _construct(monkeypatch, job, workdir=str(tmp_path))
        assert kwargs["skip_context_files"] is False
        assert kwargs["include_workspace_context"] is True
        assert kwargs["load_soul_identity"] is True
        assert kwargs["platform"] == "cron"

    def test_explicit_false_keeps_isolation(self, monkeypatch, tmp_path):
        job = {"id": "j4", "name": "iso", "workdir": str(tmp_path), "include_workspace_context": False}
        kwargs = _construct(monkeypatch, job, workdir=str(tmp_path))
        assert kwargs["skip_context_files"] is True
        assert kwargs["include_workspace_context"] is False


class TestIncludeWorkspaceContextField:
    def test_default_create_omits_field(self, tmp_cron_dir):
        from cron.jobs import create_job, get_job

        job = create_job(prompt="hello", schedule="every 1h")
        assert "include_workspace_context" not in job
        assert not get_job(job["id"]).get("include_workspace_context")

    def test_create_persists_opt_in(self, tmp_cron_dir):
        from cron.jobs import create_job, get_job

        job = create_job(prompt="hello", schedule="every 1h", include_workspace_context=True)
        assert job["include_workspace_context"] is True
        assert get_job(job["id"])["include_workspace_context"] is True

    def test_create_rejects_non_bool(self, tmp_cron_dir):
        from cron.jobs import create_job

        with pytest.raises(ValueError, match="include_workspace_context"):
            create_job(prompt="hello", schedule="every 1h", include_workspace_context="false")

    def test_update_toggles_and_validates(self, tmp_cron_dir):
        from cron.jobs import create_job, get_job, update_job

        job = create_job(prompt="hello", schedule="every 1h")
        update_job(job["id"], {"include_workspace_context": True})
        assert get_job(job["id"])["include_workspace_context"] is True
        update_job(job["id"], {"include_workspace_context": False})
        assert get_job(job["id"])["include_workspace_context"] is False
        with pytest.raises(ValueError, match="include_workspace_context"):
            update_job(job["id"], {"include_workspace_context": "yes"})
