"""Hermetic TDD suite for Task 1.2: jailed post_verify_script mechanical post-condition verification."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys

import pytest

from cron import executions as cron_executions
from cron import incidents as cron_incidents
from cron import job_definition
from cron import jobs as cron_jobs
from cron import scheduler as s
from cron import scheduler_script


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

WORKTREE_ROOT = Path(__file__).resolve().parents[2]


def test_imports_resolve_from_isolated_worktree():
    assert Path(s.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert Path(cron_jobs.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert Path(job_definition.__file__).resolve().is_relative_to(WORKTREE_ROOT)


def _init_home_and_stub_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    final_response: str = "Daily snapshot updated cleanly.",
) -> Path:
    import run_agent

    home = tmp_path / ".hermes"
    (home / "scripts").mkdir(parents=True, exist_ok=True)
    (home / "cron").mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("model: test-cron-default-model\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))

    class StubAgent:
        def __init__(self, *args, **kwargs):
            self.session_id = kwargs.get("session_id", "cron_stub")

        def run_conversation(self, *args, **kwargs):
            return {
                "final_response": final_response,
                "completed": True,
                "prompt_tokens": 40,
                "completion_tokens": 12,
                "total_tokens": 52,
            }

        def close(self):
            pass

    monkeypatch.setattr(run_agent, "AIAgent", StubAgent)
    monkeypatch.setattr(
        "hermes_cli.runtime_provider.resolve_runtime_provider",
        lambda **kwargs: {"provider": "openai", "api_key": "fixture"},
    )
    return home


def test_jobs_preserve_post_verify_fields_clamp_timeout_and_reject_post_verify_cmd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _init_home_and_stub_agent(tmp_path, monkeypatch)

    plain = cron_jobs.create_job(prompt="check", schedule="0 * * * *")
    assert "post_verify_script" not in plain
    assert "post_verify_timeout_sec" not in plain

    created = cron_jobs.create_job(
        prompt="snapshot",
        schedule="0 * * * *",
        post_verify_script="post_verify_daily_issue_snapshot.py",
        post_verify_timeout_sec=2,  # clamped to floor 5s
    )
    assert created["post_verify_script"] == "post_verify_daily_issue_snapshot.py"
    assert created["post_verify_timeout_sec"] == 5

    updated = cron_jobs.update_job(
        created["id"],
        {"post_verify_script": "post_verify_upstream_sync_watchdog.py", "post_verify_timeout_sec": 999},
    )
    assert updated is not None
    assert updated["post_verify_script"] == "post_verify_upstream_sync_watchdog.py"
    assert updated["post_verify_timeout_sec"] == 180

    stored_raw = next(j for j in cron_jobs.load_jobs() if j["id"] == created["id"])
    merged_def = job_definition.merge_job_definition(
        stored_raw,
        {
            **stored_raw,
            "post_verify_script": "post_verify_v3.py",
            "post_verify_timeout_sec": 75,
        },
    )
    assert merged_def["post_verify_script"] == "post_verify_v3.py"
    assert merged_def["post_verify_timeout_sec"] == 75

    with pytest.raises(ValueError, match="post_verify_cmd"):
        cron_jobs.update_job(created["id"], {"post_verify_cmd": "echo pwned"})


def test_passing_post_verify_script_receives_context_env_and_preserves_healthy_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cron_owner
):
    home = _init_home_and_stub_agent(tmp_path, monkeypatch, final_response="All checks healthy.")
    marker_file = tmp_path / "post_verify_env.json"
    verify_script = home / "scripts" / "post_verify_ok.py"
    verify_script.write_text(
        "import json, os, pathlib\n"
        f"pathlib.Path({str(marker_file)!r}).write_text(json.dumps({{\n"
        "    'job_id': os.environ.get('HERMES_CRON_JOB_ID'),\n"
        "    'exec_id': os.environ.get('HERMES_CRON_EXECUTION_ID'),\n"
        "    'post_verify': os.environ.get('HERMES_CRON_POST_VERIFY'),\n"
        "}), encoding='utf-8')\n",
        encoding="utf-8",
    )

    job = cron_jobs.create_job(
        prompt="Run daily snapshot.",
        schedule="0 6 * * *",
        name="daily-snapshot",
        post_verify_script="post_verify_ok.py",
    )
    exec_row = cron_executions.create_execution(job["id"], source="builtin")
    handled = s._run_one_job_body(dict(job, execution_id=exec_row["id"]))
    assert handled is True

    recorded_env = json.loads(marker_file.read_text(encoding="utf-8"))
    assert recorded_env == {
        "job_id": job["id"],
        "exec_id": exec_row["id"],
        "post_verify": "1",
    }
    stored = cron_jobs.get_job(job["id"])
    assert stored is not None
    assert stored["failure_streak"] == 0
    assert stored["last_status"] == "ok"
    audit_row = json.loads(s._usage_audit_path().read_text(encoding="utf-8-sig").splitlines()[-1])
    assert audit_row["error"] is None
    assert audit_row["total_tokens"] == 52


@pytest.mark.parametrize("exit_code,label", [(78, "snapshot_verify_78"), (5, "nerve_parity_5")])
def test_nonzero_post_verify_script_mechanically_fails_run_increments_streak_and_opens_incident(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cron_owner, exit_code: int, label: str
):
    home = _init_home_and_stub_agent(
        tmp_path,
        monkeypatch,
        final_response="Completed sync and snapshot cleanly with zero issues!",
    )
    verify_script = home / "scripts" / f"{label}.py"
    verify_script.write_text(
        "import sys\n"
        f"sys.stderr.write('{label} failed verification: stale artifact ' + ('z' * 500) + '\\n')\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )

    job = cron_jobs.create_job(
        prompt="Run sync and write receipt.",
        schedule="0 * * * *",
        name=f"job-{label}",
        post_verify_script=f"{label}.py",
    )
    exec_row = cron_executions.create_execution(job["id"], source="builtin")
    handled = s._run_one_job_body(dict(job, execution_id=exec_row["id"]))
    assert handled is True

    stored = cron_jobs.get_job(job["id"])
    assert stored is not None
    assert stored["failure_streak"] == 1
    assert stored["last_status"] == "error"
    assert stored["last_error"] is not None
    assert f"POST_VERIFY_FAILED (exit {exit_code})" in stored["last_error"]

    finished = cron_executions.get_execution(exec_row["id"])
    assert finished is not None
    assert finished["status"] == "failed"
    assert f"POST_VERIFY_FAILED (exit {exit_code})" in (finished["error"] or "")

    incidents = [row for row in cron_incidents.list_incidents() if row["job_id"] == job["id"]]
    assert len(incidents) == 1
    assert f"POST_VERIFY_FAILED (exit {exit_code})" in incidents[0]["error"]

    audit_row = json.loads(s._usage_audit_path().read_text(encoding="utf-8-sig").splitlines()[-1])
    assert f"POST_VERIFY_FAILED (exit {exit_code})" in (audit_row["error"] or "")
    assert audit_row["total_tokens"] == 52

    output_docs = list((home / "cron" / "output" / job["id"]).glob("*.md"))
    assert len(output_docs) == 1
    doc_text = output_docs[0].read_text(encoding="utf-8-sig")
    assert "## Post-Verify Failure" in doc_text


def test_post_verify_skips_on_cron_failure_marker_and_silent_unless_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cron_owner
):
    home = _init_home_and_stub_agent(
        tmp_path, monkeypatch, final_response="[CRON_FAILURE]\nAgent already detected upstream outage."
    )
    counter = tmp_path / "calls.txt"
    verify_script = home / "scripts" / "count_verify.py"
    verify_script.write_text(
        f"import pathlib\np = pathlib.Path({str(counter)!r})\n"
        "p.write_text((p.read_text() if p.exists() else '') + '1', encoding='utf-8')\n",
        encoding="utf-8",
    )

    job_fail_marker = cron_jobs.create_job(
        prompt="Run job.",
        schedule="0 * * * *",
        post_verify_script="count_verify.py",
    )
    ok_m, _doc_m, final_m, err_m = s.run_job(job_fail_marker)
    assert ok_m is True  # _apply_agent_failure_marker converts it in _run_one_job_body
    assert final_m.startswith("[CRON_FAILURE]")
    assert err_m is None
    assert not counter.exists()

    # Silent response skipped by default
    _init_home_and_stub_agent(tmp_path, monkeypatch, final_response="[SILENT]")
    job_silent = cron_jobs.create_job(
        prompt="Silent check.",
        schedule="0 * * * *",
        post_verify_script="count_verify.py",
    )
    ok_s, _doc_s, _final_s, err_s = s.run_job(job_silent)
    assert ok_s is True and err_s is None
    assert not counter.exists()

    # Opt-in post_verify_on_silent=True executes post-verify even on [SILENT]
    job_silent_enforced = dict(job_silent, post_verify_on_silent=True)
    ok_se, _doc_se, _final_se, err_se = s.run_job(job_silent_enforced)
    assert ok_se is True and err_se is None
    assert counter.read_text(encoding="utf-8") == "1"


def test_post_verify_rejects_raw_cmd_missing_traversal_ps1_symlink_and_clamps_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cron_owner
):
    home = _init_home_and_stub_agent(tmp_path, monkeypatch, final_response="All done.")

    # 1. Raw post_verify_cmd in hand-edited job dict fails closed without running shell
    marker = tmp_path / "pwned.txt"
    base_job = cron_jobs.create_job(prompt="Run.", schedule="0 * * * *")
    ok_cmd, _doc_cmd, _fin_cmd, err_cmd = s.run_job(
        {**base_job, "post_verify_cmd": f"echo pwned > {marker}"}
    )
    assert ok_cmd is False
    assert err_cmd is not None and "POST_VERIFY_FAILED" in err_cmd
    assert not marker.exists()

    # 2. Missing script fails closed
    ok_miss, _, _, err_miss = s.run_job({**base_job, "post_verify_script": "does_not_exist.py"})
    assert ok_miss is False and "POST_VERIFY_FAILED" in (err_miss or "")

    # 3. Path traversal outside HERMES_HOME/scripts/ fails closed
    outside = tmp_path / "outside.py"
    outside.write_text("print('escaped')\n", encoding="utf-8")
    ok_trav, _, _, err_trav = s.run_job({**base_job, "post_verify_script": "../../outside.py"})
    assert ok_trav is False and "POST_VERIFY_FAILED" in (err_trav or "")

    # 4. Direct .ps1 script fails closed
    ps1 = home / "scripts" / "verify.ps1"
    ps1.write_text("Write-Output 'nope'\n", encoding="utf-8")
    ok_ps1, _, _, err_ps1 = s.run_job({**base_job, "post_verify_script": "verify.ps1"})
    assert ok_ps1 is False and "POST_VERIFY_FAILED" in (err_ps1 or "")

    # 5. Symlink under HERMES_HOME/scripts/ fails closed (simulated cross-platform on win32 without elevation)
    real_py = home / "scripts" / "target.py"
    real_py.write_text("print('ok')\n", encoding="utf-8")
    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self.name == "symlinked_verify.py":
            return True
        return orig_is_symlink(self)

    (home / "scripts" / "symlinked_verify.py").write_text("print('ok')\n", encoding="utf-8")
    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    ok_sym, _, _, err_sym = s.run_job({**base_job, "post_verify_script": "symlinked_verify.py"})
    assert ok_sym is False and "POST_VERIFY_FAILED" in (err_sym or "")
    monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)

    # 6. Timeout clamping (default 60s, clamped 5..180s) & timeout failure
    observed_timeouts: list[float] = []
    orig_runner = scheduler_script._run_job_script_with_claim_heartbeat

    def spy_runner(jb, sp, workdir=None, cancel_event=None, *, extra_env=None, timeout_override=None):
        observed_timeouts.append(timeout_override)
        return False, f"Script timed out after {timeout_override}s: {sp}"

    monkeypatch.setattr(s, "_run_job_script_with_claim_heartbeat", spy_runner)
    for raw_t, expected_t in [(None, 60.0), (1, 5.0), (999, 180.0)]:
        jb = {**base_job, "post_verify_script": "target.py"}
        if raw_t is not None:
            jb["post_verify_timeout_sec"] = raw_t
        ok_t, _, _, err_t = s.run_job(jb)
        assert ok_t is False
        assert "POST_VERIFY_FAILED" in (err_t or "")
    assert observed_timeouts == [60.0, 5.0, 180.0]
    monkeypatch.setattr(s, "_run_job_script_with_claim_heartbeat", orig_runner)
