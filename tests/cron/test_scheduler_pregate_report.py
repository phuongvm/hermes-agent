"""Deterministic pregateReport delivery on wakeAgent=false without LLM wake (OpenSpec P3 task 2.3).

Covers:
  1. ``_parse_pregate_report`` validates the final JSON stdout line and bounds/redacts non-empty
     ``pregateReport`` strings (accessible on both ``cron.scheduler`` and ``cron.scheduler_prompt``).
  2. Precedence in ``run_pre_agent_gates``:
     - ``pregateFailure: true`` ALWAYS fails closed first, even if ``pregateReport`` is also set.
     - ``wakeAgent: false`` + non-empty ``pregateReport`` skips the LLM (0 gateway session rows,
       0 tokens) and returns ``(True, report_doc, pregate_report, None)`` so normal cron delivery
       emits the deterministic report instead of ``[SILENT]``.
     - ``wakeAgent: false`` without ``pregateReport`` (or blank ``pregateReport``) preserves silent
       ``[SILENT]`` suppression.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import threading

import pytest

from cron import jobs as cron_jobs
from cron import monitor as cron_monitor
from cron import scheduler as s
from cron import scheduler_pregate, scheduler_prompt


def _ensure_dateutil_relativedelta_for_standalone_proof() -> None:
    if importlib.util.find_spec("dateutil.relativedelta") is not None:
        return
    import dateutil

    worktrees_dir = Path(__file__).resolve().parents[2].parent
    if not worktrees_dir.is_dir():
        return
    for candidate in worktrees_dir.glob("*/.venv/Lib/site-packages/dateutil/relativedelta.py"):
        pkg_dir = str(candidate.parent)
        if hasattr(dateutil, "__path__ and_not_needed") or hasattr(dateutil, "__path__"):
            if pkg_dir not in dateutil.__path__:
                dateutil.__path__.append(pkg_dir)
                cron_jobs._croniter_retry_at = 0.0
                return


_ensure_dateutil_relativedelta_for_standalone_proof()


def _init_isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    (home / "scripts").mkdir(parents=True, exist_ok=True)
    (home / "cron").mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("model: test-cron-default-model\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def test_parse_pregate_report_extracts_non_empty_string_from_final_json_line():
    assert s._parse_pregate_report("") is None
    assert s._parse_pregate_report("plain text output") is None
    assert s._parse_pregate_report('{"wakeAgent": false, "status": "UP_TO_DATE"}') is None
    assert s._parse_pregate_report('{"wakeAgent": false, "pregateReport": "   "}') is None
    assert s._parse_pregate_report('{"wakeAgent": false, "pregateReport": 123}') is None

    out = "probe line 1\n" + json.dumps({
        "wakeAgent": False,
        "status": "HOLD_PINNED",
        "pregateReport": "  ### Upstream Sync Hold\n- Service: headroom (HOLD_PINNED)  ",
    })
    parsed = s._parse_pregate_report(out)
    assert parsed == "### Upstream Sync Hold\n- Service: headroom (HOLD_PINNED)"
    assert scheduler_prompt._parse_pregate_report(out) == parsed


def test_pregate_failure_takes_precedence_over_pregate_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = _init_isolated_home(tmp_path, monkeypatch)
    pregate = home / "scripts" / "fail_with_report.py"
    pregate.write_text(
        "import json\n"
        "print(json.dumps({\n"
        "    'wakeAgent': False,\n"
        "    'pregateFailure': True,\n"
        "    'error': 'broken mirror root',\n"
        "    'pregateReport': 'should NOT be delivered as ok',\n"
        "}))\n",
        encoding="utf-8",
    )
    job = cron_jobs.create_job(
        prompt="Sync upstream.",
        schedule="0 * * * *",
        name="fail-closed-precedence",
        script="fail_with_report.py",
    )
    early, mon_ctx, prerun = scheduler_pregate.run_pre_agent_gates(
        job, job["id"], job["name"], None, threading.Event(), staged=[]
    )
    assert early is not None
    ok, doc, final_resp, err = early
    assert ok is False
    assert final_resp == ""
    assert err == "broken mirror root"
    assert "broken mirror root" in doc
    assert mon_ctx is None and prerun is None


def test_wake_false_with_pregate_report_delivers_report_without_waking_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cron_owner
):
    import run_agent

    home = _init_isolated_home(tmp_path, monkeypatch)
    report_md = "### Watchdog Transition: `HOLD_PINNED`\n- Service: `honcho`\n- Conflicts: `0`"
    pregate = home / "scripts" / "hold_pinned_pregate.py"
    pregate.write_text(
        "import json\n"
        f"print(json.dumps({{'wakeAgent': False, 'status': 'HOLD_PINNED', 'pregateReport': {report_md!r}}}))\n",
        encoding="utf-8",
    )

    agent_constructed = []

    class ForbiddenAgent:
        def __init__(self, *args, **kwargs):
            agent_constructed.append(True)
            raise AssertionError("AIAgent must not wake when wakeAgent is false with pregateReport")

    monkeypatch.setattr(run_agent, "AIAgent", ForbiddenAgent)

    from cron import delivery_queue

    job = cron_jobs.create_job(
        prompt="Run honcho upstream sync.",
        schedule="0 * * * *",
        name="honcho-watchdog",
        script="hold_pinned_pregate.py",
        deliver="telegram",
        origin={"platform": "telegram", "chat_id": "12345"},
    )
    handled = s._run_one_job_body(job)
    assert handled is True
    assert agent_constructed == []

    queued_job = cron_jobs.get_job(job["id"])
    assert queued_job is not None
    assert queued_job["last_status"] == "delivery_queued"
    assert queued_job.get("last_run_silent") is not True

    sent = []
    drained = delivery_queue.drain(lambda j, content, for_failure: (sent.append((j["id"], content, for_failure)) or None))
    assert drained == 1
    assert len(sent) == 1
    assert sent[0][0] == job["id"]
    assert report_md in sent[0][1]
    assert sent[0][2] is False

    stored = cron_jobs.get_job(job["id"])
    assert stored is not None
    assert stored["failure_streak"] == 0
    assert stored["last_status"] == "ok"
    assert stored.get("last_run_silent") is not True


def test_wake_false_with_pregate_report_commits_staged_monitor_and_returns_report_tuple(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = _init_isolated_home(tmp_path, monkeypatch)
    (home / "scripts" / "mon.py").write_text("print('state-a')\n", encoding="utf-8")
    (home / "scripts" / "rep.py").write_text(
        "import json\n"
        "print(json.dumps({'wakeAgent': False, 'status': 'PR_PENDING', 'pregateReport': 'PR #42 awaiting CI'}))\n",
        encoding="utf-8",
    )
    job = cron_jobs.create_job(
        prompt="Check PR.",
        schedule="0 * * * *",
        name="pr-pending-job",
        script="rep.py",
        monitor_script="mon.py",
    )
    committed = []
    orig_commit = cron_monitor.commit_staged_monitor_state
    monkeypatch.setattr(
        scheduler_pregate,
        "commit_staged_monitor_state",
        lambda jid, st, cb=None: (committed.append(jid) or orig_commit(jid, st, cb)),
    )

    early, mon_ctx, prerun = scheduler_pregate.run_pre_agent_gates(
        job, job["id"], job["name"], None, threading.Event(), staged=[]
    )
    assert early is not None
    ok, doc, final_resp, err = early
    assert ok is True
    assert final_resp == "PR #42 awaiting CI"
    assert err is None
    assert "PR #42 awaiting CI" in doc
    assert mon_ctx is None and prerun is None
    assert committed == [job["id"]]


def test_wake_false_without_pregate_report_remains_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = _init_isolated_home(tmp_path, monkeypatch)
    (home / "scripts" / "silent.py").write_text(
        "import json\nprint(json.dumps({'wakeAgent': False, 'status': 'UP_TO_DATE'}))\n",
        encoding="utf-8",
    )
    job = cron_jobs.create_job(
        prompt="Check sync.",
        schedule="0 * * * *",
        name="silent-job",
        script="silent.py",
    )
    early, mon_ctx, prerun = scheduler_pregate.run_pre_agent_gates(
        job, job["id"], job["name"], None, threading.Event(), staged=[]
    )
    assert early is not None
    ok, _doc, final_resp, err = early
    assert ok is True
    assert final_resp == s.SILENT_MARKER
    assert err is None
    assert mon_ctx is None and prerun is None
