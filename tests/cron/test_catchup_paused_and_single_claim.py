"""Regression tests for the 2026-12-17 19:40 catch-up storm guards.

Covers:
1. Paused and disabled jobs (including ``pause_job``, ``enabled=False``, half-paused records,
   ``state="disabled"``, and jobs paused between ``get_due_jobs()`` and dispatch) with stale past
   ``next_run_at`` MUST NOT emit ``missed`` rows, ``builtin`` execution rows, or fire claims.
2. Active jobs with stale ``next_run_at`` collapsed into catch-up MUST acquire at most one fire
   claim with single ownership — no concurrent duplicate ``missed`` + double ``builtin`` claim
   race across overlapping ``tick(sync=False)`` and concurrent ticker processes (with or without
   ``HERMES_MACHINE_ID``).
"""

from __future__ import annotations

import concurrent.futures
from datetime import timedelta
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from cron import executions, jobs, scheduler, scheduler_tick

REPO_ROOT = Path(__file__).resolve().parents[2]


def _ensure_dateutil_relativedelta_for_standalone_proof() -> None:
    """If the active venv has a corrupted empty ``dateutil/`` namespace dir (so ``croniter``
    cannot import ``dateutil.relativedelta`` under ``python -E``), attach an intact sibling
    worktree's ``dateutil`` package path without mutating the primary checkout."""
    if importlib.util.find_spec("dateutil.relativedelta") is not None:
        return
    import dateutil  # namespace package when dateutil/ dir is empty

    worktrees_dir = REPO_ROOT.parent
    if not worktrees_dir.is_dir():
        return
    for candidate in worktrees_dir.glob("*/.venv/Lib/site-packages/dateutil/relativedelta.py"):
        pkg_dir = str(candidate.parent)
        if hasattr(dateutil, "__path__") and pkg_dir not in dateutil.__path__:
            dateutil.__path__.append(pkg_dir)
            jobs._croniter_retry_at = 0.0
            return


_ensure_dateutil_relativedelta_for_standalone_proof()


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "hermes_home"
    (home / "cron" / "output").mkdir(parents=True)
    (home / "scripts").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(jobs, "HERMES_DIR", home)
    monkeypatch.setattr(jobs, "CRON_DIR", home / "cron")
    monkeypatch.setattr(jobs, "JOBS_FILE", home / "cron" / "jobs.json")
    monkeypatch.setattr(jobs, "OUTPUT_DIR", home / "cron" / "output")
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", home / "cron" / "executions.db")
    monkeypatch.setattr(scheduler, "_hermes_home", home)
    monkeypatch.setattr(scheduler, "_should_yield_tick_to_fresh_gateway", lambda: None)
    monkeypatch.setattr(scheduler, "_sweep_mcp_orphans", lambda: None)
    scheduler._running_job_ids.clear()
    scheduler._running_since.clear()
    scheduler._running_futures.clear()
    scheduler._running_registration_owners.clear()
    with jobs.use_cron_store(home):
        yield home
    scheduler._shutdown_parallel_pool()


def test_paused_and_disabled_jobs_with_stale_next_run_emit_zero_missed_rows_or_claims(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran_ids: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "run_job",
        lambda job, **_kw: (ran_ids.append(job["id"]) or True, "ok", "ok", None),
    )

    j_paused = jobs.create_job(
        prompt="paused via api", schedule="every 1h", name="paused_api", deliver="local", catch_up=True
    )
    jobs.pause_job(j_paused["id"], reason="operator pause")

    j_disabled_flag = jobs.create_job(
        prompt="disabled flag", schedule="every 1h", name="disabled_flag", deliver="local", catch_up=True
    )
    j_half_paused = jobs.create_job(
        prompt="half paused", schedule="every 1h", name="half_paused", deliver="local", catch_up=True
    )
    j_state_disabled = jobs.create_job(
        prompt="state disabled", schedule="every 1h", name="state_disabled", deliver="local", catch_up=True
    )
    j_active = jobs.create_job(
        prompt="active control", schedule="every 1h", name="active_control", deliver="local", catch_up=True
    )

    stale_iso = (jobs._hermes_now() - timedelta(hours=4, minutes=5)).isoformat()
    stored = jobs.load_jobs()
    for row in stored:
        row["next_run_at"] = stale_iso
        if row["id"] == j_disabled_flag["id"]:
            row["enabled"] = False
            row["state"] = "scheduled"
        elif row["id"] == j_half_paused["id"]:
            row["enabled"] = True
            row["state"] = "paused"
        elif row["id"] == j_state_disabled["id"]:
            row["enabled"] = True
            row["state"] = "disabled"
    jobs.save_jobs(stored)

    non_runnable_ids = [
        j_paused["id"],
        j_disabled_flag["id"],
        j_half_paused["id"],
        j_state_disabled["id"],
    ]

    for jid in non_runnable_ids:
        assert jobs.claim_job_for_fire(jid) is False

    executed_count = scheduler.tick(verbose=False, sync=True)
    assert executed_count == 1
    assert ran_ids == [j_active["id"]]

    for jid in non_runnable_ids:
        assert executions.list_executions(job_id=jid) == []
        persisted = jobs.get_job(jid)
        assert persisted is not None
        assert persisted.get("fire_claim") is None
        assert persisted["enabled"] is False

    active_rows = executions.list_executions(job_id=j_active["id"])
    assert sorted(r["status"] for r in active_rows) == ["completed", "missed"]


def test_job_paused_between_due_scan_and_dispatch_emits_zero_execution_or_claim_rows(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran_ids: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "run_job",
        lambda job, **_kw: (ran_ids.append(job["id"]) or True, "ok", "ok", None),
    )

    job = jobs.create_job(
        prompt="paused mid tick", schedule="every 1h", name="paused_mid_tick", deliver="local", catch_up=False
    )
    due_iso = (jobs._hermes_now() - timedelta(seconds=15)).isoformat()
    stored = jobs.load_jobs()
    stored[0]["next_run_at"] = due_iso
    jobs.save_jobs(stored)

    due_jobs = jobs.get_due_jobs()
    assert [j["id"] for j in due_jobs] == [job["id"]]

    # Operator pauses the job right after get_due_jobs() and before advance/submit:
    jobs.pause_job(job["id"], reason="paused during storm")
    paused_next_before_advance = jobs.get_job(job["id"])["next_run_at"]

    due_jobs = scheduler_tick._advance_or_drop_recurring(scheduler, due_jobs)
    assert jobs.get_job(job["id"])["next_run_at"] == paused_next_before_advance

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = scheduler._submit_with_guard(
            due_jobs[0],
            pool,
            lambda j: scheduler._process_due_job(j, None, None, False),
        )
        assert fut is None

    assert ran_ids == []
    assert executions.list_executions(job_id=job["id"]) == []
    assert jobs.get_job(job["id"]).get("fire_claim") is None


@pytest.mark.parametrize("machine_id", ["", "agent4070"])
def test_active_catchup_single_claim_no_concurrent_missed_or_double_builtin_race_across_processes(
    tmp_path: Path, machine_id: str
) -> None:
    home = tmp_path / f"home_{machine_id or 'default'}"
    (home / "cron" / "output").mkdir(parents=True)
    env = dict(os.environ, HERMES_HOME=str(home))
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    if machine_id:
        env["HERMES_MACHINE_ID"] = machine_id
    else:
        env.pop("HERMES_MACHINE_ID", None)

    setup_code = f"""
import sys
sys.path.insert(0, {str(REPO_ROOT)!r})
from datetime import timedelta
from cron import jobs

active = jobs.create_job(
    prompt="storm catchup", schedule="every 1h", name="storm_active", deliver="local", catch_up=True
)
paused = jobs.create_job(
    prompt="storm paused", schedule="every 1h", name="storm_paused", deliver="local", catch_up=True
)
jobs.pause_job(paused["id"])
stale = (jobs._hermes_now() - timedelta(hours=4, minutes=2)).isoformat()
stored = jobs.load_jobs()
for row in stored:
    row["next_run_at"] = stale
jobs.save_jobs(stored)
print(active["id"], paused["id"])
"""
    ids_out = subprocess.check_output(
        [sys.executable, "-B", "-c", setup_code], env=env, text=True, timeout=30
    ).strip()
    active_id, paused_id = ids_out.split()

    tick1_released = home / "tick1_released.flag"
    p2_imported = home / "p2_imported.flag"
    p2_ticked = home / "p2_ticked.flag"
    p1_code = f"""
import sys, time
sys.path.insert(0, {str(REPO_ROOT)!r})
from pathlib import Path
from cron import scheduler

scheduler._should_yield_tick_to_fresh_gateway = lambda: None
scheduler._sweep_mcp_orphans = lambda: None
scheduler.run_job = lambda *a, **kw: (True, "ok", "ok", None)

orig_claim = scheduler.claim_job_for_fire
def queued_storm_claim(*a, **kw):
    deadline = time.monotonic() + 3.0
    while not Path({str(p2_ticked)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return orig_claim(*a, **kw)

scheduler.claim_job_for_fire = queued_storm_claim
deadline = time.monotonic() + 10.0
while not Path({str(p2_imported)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
scheduler.tick(verbose=False, sync=False)
Path({str(tick1_released)!r}).write_text("1", encoding="utf-8")
deadline = time.monotonic() + 5.0
while scheduler.get_running_job_ids() and time.monotonic() < deadline:
    time.sleep(0.02)
scheduler._shutdown_parallel_pool()
"""
    p2_code = f"""
import sys, time
sys.path.insert(0, {str(REPO_ROOT)!r})
from pathlib import Path
from cron import scheduler

scheduler._should_yield_tick_to_fresh_gateway = lambda: None
scheduler._sweep_mcp_orphans = lambda: None
scheduler.run_job = lambda *a, **kw: (True, "ok", "ok", None)
Path({str(p2_imported)!r}).write_text("1", encoding="utf-8")
deadline = time.monotonic() + 10.0
while not Path({str(tick1_released)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
scheduler.tick(verbose=False, sync=True)
Path({str(p2_ticked)!r}).write_text("1", encoding="utf-8")
scheduler._shutdown_parallel_pool()
"""

    p2 = subprocess.Popen(
        [sys.executable, "-B", "-c", p2_code],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p1 = subprocess.Popen(
        [sys.executable, "-B", "-c", p1_code],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out1, err1 = p1.communicate(timeout=20)
    out2, err2 = p2.communicate(timeout=20)
    assert p1.returncode == 0, f"p1 failed:\n{out1}\n{err1}"
    assert p2.returncode == 0, f"p2 failed:\n{out2}\n{err2}"

    inspect_code = f"""
import json, sys
sys.path.insert(0, {str(REPO_ROOT)!r})
from cron import executions, jobs

print(json.dumps({{
    "active_rows": executions.list_executions(job_id={active_id!r}),
    "paused_rows": executions.list_executions(job_id={paused_id!r}),
    "active_job": jobs.get_job({active_id!r}),
    "paused_job": jobs.get_job({paused_id!r}),
}}))
"""
    import json

    verdict = json.loads(
        subprocess.check_output(
            [sys.executable, "-B", "-c", inspect_code], env=env, text=True, timeout=20
        )
    )

    assert verdict["paused_rows"] == []
    assert verdict["paused_job"].get("fire_claim") is None

    active_rows = verdict["active_rows"]
    missed_rows = [r for r in active_rows if r["status"] == "missed"]
    builtin_rows = [r for r in active_rows if r["source"] == "builtin"]
    claim_lost_rows = [
        r for r in active_rows if "fire claim" in str(r.get("error") or "").lower()
    ]

    assert len(missed_rows) == 1, f"Expected 1 collapsed missed row, got: {active_rows}"
    assert len(builtin_rows) == 1, f"Expected 1 single-owner builtin claim, got: {active_rows}"
    assert builtin_rows[0]["status"] == "completed"
    assert claim_lost_rows == [], f"Unexpected fire-claim race failure: {claim_lost_rows}"
    assert "pending_slot" not in verdict["active_job"]


def test_crashed_dispatch_recovers_pending_slot_once_even_with_hermes_machine_id(
    tmp_path: Path,
) -> None:
    home = tmp_path / "crash_recovery_home"
    (home / "cron" / "output").mkdir(parents=True)
    env = dict(os.environ, HERMES_HOME=str(home), HERMES_MACHINE_ID="agent4070")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)

    crash_code = """
import os
from datetime import timedelta
from cron import jobs, scheduler

job = jobs.create_job(prompt="crash test", schedule="every 1h", name="crash_slot", deliver="local")
stored = jobs.load_jobs()
stored[0]["next_run_at"] = (jobs._hermes_now() - timedelta(minutes=1)).isoformat()
jobs.save_jobs(stored)
print(job["id"], flush=True)

scheduler._should_yield_tick_to_fresh_gateway = lambda: None
scheduler.create_execution = lambda *a, **k: os._exit(137)
scheduler.tick(verbose=False, sync=True)
"""
    crashed = subprocess.run(
        [sys.executable, "-B", "-c", crash_code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert crashed.returncode == 137, crashed.stderr
    job_id = crashed.stdout.strip().splitlines()[0]

    recover_code = f"""
import json
from cron import executions, jobs, scheduler

scheduler._should_yield_tick_to_fresh_gateway = lambda: None
scheduler._sweep_mcp_orphans = lambda: None
scheduler.run_job = lambda *a, **kw: (True, "recovered", "recovered", None)
ran = scheduler.tick(verbose=False, sync=True)
scheduler._shutdown_parallel_pool()
print(json.dumps({{
    "ran": ran,
    "rows": executions.list_executions(job_id={job_id!r}),
    "job": jobs.get_job({job_id!r}),
}}))
"""
    import json

    recovered = json.loads(
        subprocess.check_output(
            [sys.executable, "-B", "-c", recover_code], env=env, text=True, timeout=30
        )
    )
    assert recovered["ran"] == 1
    assert [r["status"] for r in recovered["rows"]] == ["completed"]
    assert "pending_slot" not in recovered["job"]


def test_same_process_orphaned_pending_slot_restores_and_fires_once_on_next_tick(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#107485 durability regression: if tick 1 in THIS process advances ``next_run_at`` and stamps
    ``pending_slot`` but dispatch fails before ``claim_job_for_fire`` (e.g. ``create_execution``
    raises), tick 2 in the SAME process must restore the orphaned slot, fire it once, and clear
    ``pending_slot``."""
    fires: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "run_job",
        lambda job, **_kw: (fires.append(job["id"]) or True, "ok", "ok", None),
    )

    job = jobs.create_job(
        prompt="same process orphan recovery",
        schedule="every 1h",
        name="same_proc_orphan",
        deliver="local",
        catch_up=True,
    )
    due_slot = (jobs._hermes_now() - timedelta(minutes=1)).replace(microsecond=0).isoformat()
    stored = jobs.load_jobs()
    stored[0]["next_run_at"] = due_slot
    jobs.save_jobs(stored)

    # Tick 1: create_execution fails after get_due_jobs() fast-forwarded/advanced next_run_at
    with pytest.MonkeyPatch.context() as mp1:
        mp1.setattr(
            scheduler,
            "create_execution",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("transient sqlite lock")),
        )
        assert scheduler.tick(verbose=False, sync=True) == 0

    assert fires == []
    after_tick1 = jobs.get_job(job["id"])
    assert after_tick1 is not None
    assert "pending_slot" in after_tick1

    # Tick 2 (same process): must restore pending_slot, run once, and clear pending_slot
    assert scheduler.tick(verbose=False, sync=True) == 1
    assert fires == [job["id"]]
    after_tick2 = jobs.get_job(job["id"])
    assert after_tick2 is not None
    assert "pending_slot" not in after_tick2
    rows = executions.list_executions(job_id=job["id"])
    assert [r["status"] for r in rows] == ["completed"]
    from cron.occurrences import scheduled_instant

    assert rows[0]["scheduled_instant"] == scheduled_instant(due_slot)

    # Tick 3: stays future-scheduled and does not replay
    assert scheduler.tick(verbose=False, sync=True) == 0
    assert fires == [job["id"]]
