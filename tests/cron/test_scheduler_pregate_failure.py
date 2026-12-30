"""Hermetic TDD suite for Task 1.1: pregateFailure fail-closed pre-gate & script env/timeout forwarding."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import threading

import pytest

from cron import executions as cron_executions
from cron import jobs as cron_jobs
from cron import monitor as cron_monitor
from cron import scheduler as s
from cron import scheduler_pregate, scheduler_prompt, scheduler_script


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
    assert Path(scheduler_pregate.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert Path(scheduler_prompt.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert Path(scheduler_script.__file__).resolve().is_relative_to(WORKTREE_ROOT)


def _init_isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    (home / "scripts").mkdir(parents=True, exist_ok=True)
    (home / "cron").mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("model: test-cron-default-model\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def test_run_job_script_and_heartbeat_forward_extra_env_timeout_and_block_ps1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = _init_isolated_home(tmp_path, monkeypatch)

    env_probe = home / "scripts" / "env_probe.py"
    env_probe.write_text(
        "import json, os\n"
        "print(json.dumps({\n"
        "    'job_id': os.environ.get('HERMES_CRON_JOB_ID'),\n"
        "    'exec_id': os.environ.get('HERMES_CRON_EXECUTION_ID'),\n"
        "    'custom': os.environ.get('HERMES_TEST_EXTRA_FLAG'),\n"
        "}))\n",
        encoding="utf-8",
    )

    job = {
        "id": "a23531e9d8d6",
        "execution_id": "exec_12345",
        "schedule": {"kind": "cron", "expr": "15 3 * * *"},
    }
    ok, out = scheduler_script._run_job_script_with_claim_heartbeat(
        job,
        "env_probe.py",
        extra_env={"HERMES_TEST_EXTRA_FLAG": "from_scheduler"},
        timeout_override=15.0,
    )
    assert ok is True
    payload = json.loads(out)
    assert payload == {
        "job_id": "a23531e9d8d6",
        "exec_id": "exec_12345",
        "custom": "from_scheduler",
    }

    slow_script = home / "scripts" / "slow_probe.py"
    slow_script.write_text("import time\ntime.sleep(5)\nprint('late')\n", encoding="utf-8")
    ok_slow, out_slow = scheduler_script._run_job_script(
        "slow_probe.py",
        timeout_override=0.3,
    )
    assert ok_slow is False
    assert "timed out" in out_slow.lower()

    ps1_script = home / "scripts" / "direct_watchdog.ps1"
    ps1_script.write_text("Write-Output 'should not execute'\n", encoding="utf-8")
    ok_ps1, out_ps1 = scheduler_script._run_job_script("direct_watchdog.ps1")
    assert ok_ps1 is False
    assert "blocked" in out_ps1.lower() or "unsupported" in out_ps1.lower()


def test_parse_pregate_failure_bounds_and_validates_final_json_line():
    assert scheduler_prompt._parse_pregate_failure("") is None
    assert scheduler_prompt._parse_pregate_failure('{"wakeAgent": false, "status": "UP_TO_DATE"}') is None
    assert scheduler_prompt._parse_pregate_failure('{"wakeAgent": false, "pregateFailure": false, "error": "x"}') is None
    assert scheduler_prompt._parse_pregate_failure('{"wakeAgent": false, "pregateFailure": "true", "error": "x"}') is None
    assert scheduler_prompt._parse_pregate_failure("not json at all") is None

    long_error = "mirror broken: " + ("x" * 700)
    parsed = scheduler_prompt._parse_pregate_failure(
        "diagnostic line 1\n" + json.dumps({"wakeAgent": False, "pregateFailure": True, "error": long_error})
    )
    assert parsed is not None
    assert len(parsed) <= 500
    assert parsed.startswith("mirror broken:")

    reason_only = scheduler_prompt._parse_pregate_failure(
        json.dumps({"wakeAgent": False, "pregateFailure": True, "reason": "pending_queue_stagnation"})
    )
    assert reason_only == "pending_queue_stagnation"


def test_up_to_date_wake_false_suppresses_llm_with_zero_agent_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cron_owner
):
    import run_agent

    home = _init_isolated_home(tmp_path, monkeypatch)
    pregate = home / "scripts" / "up_to_date_pregate.py"
    pregate.write_text(
        "import json, os\n"
        "assert os.environ.get('HERMES_CRON_JOB_ID'), 'missing HERMES_CRON_JOB_ID'\n"
        "print(json.dumps({'wakeAgent': False, 'status': 'UP_TO_DATE', 'service': 'headroom'}))\n",
        encoding="utf-8",
    )

    agent_constructed = []

    class ForbiddenAgent:
        def __init__(self, *args, **kwargs):
            agent_constructed.append(True)
            raise AssertionError("AIAgent must not be constructed when wakeAgent is false")

    monkeypatch.setattr(run_agent, "AIAgent", ForbiddenAgent)

    job = cron_jobs.create_job(
        prompt="Run upstream sync.",
        schedule="0 * * * *",
        name="headroom-watchdog",
        script="up_to_date_pregate.py",
    )
    handled = s._run_one_job_body(job)
    assert handled is True
    assert agent_constructed == []

    stored = cron_jobs.get_job(job["id"])
    assert stored is not None
    assert stored["failure_streak"] == 0
    assert stored["last_status"] == "ok"
    assert stored["last_run_silent"] is True


@pytest.mark.parametrize("exit_code", [0, 6])
def test_pregate_failure_fails_closed_via_authority_and_marks_job_failed_without_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cron_owner, exit_code: int
):
    import run_agent

    home = _init_isolated_home(tmp_path, monkeypatch)
    pregate = home / "scripts" / "stagnation_pregate.py"
    pregate.write_text(
        "import json, os, sys\n"
        "job_id = os.environ.get('HERMES_CRON_JOB_ID', '')\n"
        "print('checking stagnation lease...')\n"
        "print(json.dumps({\n"
        "    'wakeAgent': False,\n"
        "    'pregateFailure': True,\n"
        "    'reason_code': 'STAGNATION_BLOCKED',\n"
        "    'error': f'STAGNATION_BLOCKED for {job_id}: 81 conflicts unchanged',\n"
        "}))\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )

    agent_constructed = []

    class ForbiddenAgent:
        def __init__(self, *args, **kwargs):
            agent_constructed.append(True)
            raise AssertionError("AIAgent must not wake on pregateFailure=true")

    monkeypatch.setattr(run_agent, "AIAgent", ForbiddenAgent)

    job = cron_jobs.create_job(
        prompt="Sync upstream.",
        schedule="15 3 * * *",
        name="hermes-upstream-watchdog",
        script="stagnation_pregate.py",
    )
    exec_row = cron_executions.create_execution(job["id"], source="builtin")
    handled = s._run_one_job_body(dict(job, execution_id=exec_row["id"]))
    assert handled is True
    assert agent_constructed == []

    stored = cron_jobs.get_job(job["id"])
    assert stored is not None
    assert stored["failure_streak"] == 1
    assert stored["last_status"] == "error"
    assert "STAGNATION_BLOCKED" in (stored["last_error"] or "")

    finished_exec = cron_executions.get_execution(exec_row["id"])
    assert finished_exec is not None
    assert finished_exec["status"] == "failed"
    assert "STAGNATION_BLOCKED" in (finished_exec["error"] or "")


def test_pregate_failure_commits_staged_monitor_state_before_early_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = _init_isolated_home(tmp_path, monkeypatch)
    mon = home / "scripts" / "mon.py"
    mon.write_text("print('changed-state-v2')\n", encoding="utf-8")
    pregate = home / "scripts" / "fail_pregate.py"
    pregate.write_text(
        "import json\n"
        "print(json.dumps({'wakeAgent': False, 'pregateFailure': True, 'error': 'mirror unreachable'}))\n",
        encoding="utf-8",
    )

    job = cron_jobs.create_job(
        prompt="Check mirror.",
        schedule="0 * * * *",
        name="monitored-pregate",
        script="fail_pregate.py",
        monitor_script="mon.py",
    )
    committed = []
    orig_commit = cron_monitor.commit_staged_monitor_state

    def spy_commit(jid, state, claim_by=None):
        committed.append((jid, state, claim_by))
        return orig_commit(jid, state, claim_by)

    monkeypatch.setattr(scheduler_pregate, "commit_staged_monitor_state", spy_commit)

    staged: list = []
    early, mon_ctx, prerun = scheduler_pregate.run_pre_agent_gates(
        job, job["id"], job["name"], None, threading.Event(), staged=staged
    )
    assert early is not None
    success, doc, answer, err = early
    assert success is False
    assert answer == ""
    assert err == "mirror unreachable"
    assert "mirror unreachable" in doc
    assert mon_ctx is None and prerun is None
    assert len(committed) == 1
    assert committed[0][0] == job["id"]


def test_legacy_nonzero_script_without_pregate_failure_preserves_script_error_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = _init_isolated_home(tmp_path, monkeypatch)
    legacy = home / "scripts" / "legacy_collect.py"
    legacy.write_text(
        "import sys\n"
        "sys.stderr.write('transient curl failure\\n')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    job = cron_jobs.create_job(
        prompt="Analyze collected metrics.",
        schedule="0 * * * *",
        name="legacy-script-job",
        script="legacy_collect.py",
    )
    early, _mon_ctx, prerun = scheduler_pregate.run_pre_agent_gates(
        job, job["id"], job["name"], None, threading.Event(), staged=[]
    )
    assert early is None
    assert prerun is not None
    assert prerun[0] is False

    assembled = scheduler_prompt._build_job_prompt(job, prerun_script=prerun)
    assert assembled is not None
    assert "## Script Error" in assembled
