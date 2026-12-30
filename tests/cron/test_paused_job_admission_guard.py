"""Regression suite for CRON-20261230-09 (DISABLED_JOB_UNEXPECTED_EXECUTION).

Verifies fail-closed paused/disabled guards across all cron admission, catch-up,
pending-slot restore, external-worker handoff, authority reconcile, and execution
entrypoints so a job with ``not job.get("enabled", True)`` or ``state == "paused"``
(or any pause marker) NEVER dispatches or executes.
"""

from __future__ import annotations

import concurrent.futures
from contextlib import asynccontextmanager
from datetime import timedelta
import importlib.util
import json
from pathlib import Path

import pytest

from cron import (
    executions,
    incidents,
    jobs,
    occurrences,
    scheduler,
    scheduler_authority,
    scheduler_provider,
)
from hermes_cli import gateway_client
from tests.cron.conftest import owner_execution_runner

REPO_ROOT = Path(__file__).resolve().parents[2]


def _ensure_dateutil_relativedelta_for_standalone_proof() -> None:
    """Attach a sibling worktree's intact ``dateutil`` if ``python -E`` hits an empty namespace dir."""
    if importlib.util.find_spec("dateutil.relativedelta") is not None:
        return
    import dateutil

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


def test_imports_resolve_from_isolated_worktree() -> None:
    assert Path(jobs.__file__).resolve().is_relative_to(REPO_ROOT)
    assert Path(scheduler.__file__).resolve().is_relative_to(REPO_ROOT)


def test_unclaimed_pending_slot_and_restore_refuse_paused_or_disabled_job(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paused/disabled job carrying a leftover ``pending_slot`` must return ``None`` from
    ``unclaimed_pending_slot``, clear the stale stamp on scan, emit zero catch-up/missed rows,
    and never execute."""
    ran: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "run_job",
        lambda job, **_kw: (ran.append(job["id"]) or True, "doc", "ok", None),
    )

    job = jobs.create_job(
        prompt="Hermes - Daily Upstream Sync Watchdog",
        schedule="every 2h",
        name="hermes-upstream-sync",
        deliver="local",
        catch_up=True,
    )
    now = jobs._hermes_now()
    stale_slot = (now - timedelta(hours=18)).replace(microsecond=0).isoformat()
    paused_at = "2026-12-29T07:31:57+07:00"

    stored = jobs.load_jobs()
    stored[0].update(
        enabled=False,
        state="paused",
        paused_at=paused_at,
        paused_reason="manual_commander_reconcile",
        next_run_at=(now + timedelta(hours=2)).isoformat(),
        pending_slot={
            "scheduled_at": stale_slot,
            "at": (now - timedelta(hours=18)).isoformat(),
            "by": "dead-host:999999",
        },
    )
    jobs.save_jobs(stored)

    raw_paused = jobs.load_jobs()[0]
    assert occurrences.unclaimed_pending_slot(raw_paused, now) is None

    scan = jobs._DueScan(jobs.load_jobs(), now)
    assert jobs._restore_unclaimed_slot(dict(raw_paused), scan) is None
    assert jobs._evaluate_due_job(dict(raw_paused), scan, 1800.0) is False

    assert scheduler.tick(verbose=False, sync=True) == 0
    assert ran == []
    assert executions.list_executions(job_id=job["id"]) == []
    persisted = jobs.load_jobs()[0]
    assert "pending_slot" not in persisted
    assert persisted["enabled"] is False
    assert persisted["state"] == "paused"


def test_half_paused_raw_record_without_paused_at_blocked_by_submit_with_guard(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``get_job()`` normalizes ``enabled=True, state='paused', paused_at=None`` to
    ``state='scheduled'`` for UI listings. ``_submit_with_guard`` must inspect raw persisted
    runnability so half-paused records without ``paused_at`` never dispatch."""
    ran: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "run_job",
        lambda job, **_kw: (ran.append(job["id"]) or True, "doc", "ok", None),
    )

    job = jobs.create_job(prompt="half paused", schedule="every 1h", name="half_paused_raw", deliver="local")
    due_snapshot = dict(job)

    # Simulate an external writer setting state="paused" without paused_at after due scan:
    stored = jobs.load_jobs()
    stored[0]["enabled"] = True
    stored[0]["state"] = "paused"
    stored[0]["paused_at"] = None
    jobs.save_jobs(stored)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = scheduler._submit_with_guard(
            due_snapshot,
            pool,
            lambda j: scheduler._process_due_job(j, None, None, False),
        )
        assert fut is None

    assert ran == []
    assert executions.list_executions(job_id=job["id"]) == []


def test_submit_with_guard_fails_closed_when_store_read_errors(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ``jobs.json`` cannot be read during pre-dispatch verification, ``_submit_with_guard``
    must fail closed rather than swallowing the exception and dispatching an unverified job."""
    ran: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "run_job",
        lambda job, **_kw: (ran.append(job["id"]) or True, "doc", "ok", None),
    )

    job = jobs.create_job(prompt="transient io", schedule="every 1h", name="io_fail_closed", deliver="local")
    due_snapshot = dict(job)
    jobs.pause_job(job["id"], reason="paused during store contention")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            jobs,
            "load_jobs",
            lambda: (_ for _ in ()).throw(RuntimeError("Failed to read cron database: sharing violation")),
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = scheduler._submit_with_guard(
                due_snapshot,
                pool,
                lambda j: scheduler._process_due_job(j, None, None, False),
            )
            assert fut is None

    assert ran == []
    assert executions.list_executions(job_id=job["id"]) == []


def test_pre_claimed_job_paused_before_run_one_job_never_executes(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job claimed via ``claim_job_for_fire`` / ``provider.claim_fire`` and then paused before
    ``run_one_job`` starts (or passed directly as a paused snapshot) must abort fail-closed,
    release its ``fire_claim``, write zero output/incidents, and never call ``run_job``."""
    ran: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "run_job",
        lambda job, **_kw: (ran.append(job["id"]) or True, "doc", "ok", None),
    )

    job = jobs.create_job(prompt="pre-claimed pause", schedule="every 1h", name="pre_claimed", deliver="local")
    provider = scheduler_provider.InProcessCronScheduler()
    claimed_snapshot = provider.claim_fire(job["id"])
    assert isinstance(claimed_snapshot, dict)
    execution_id = claimed_snapshot["execution_id"]

    # Operator pauses job after claim_fire() succeeded, before fire_claimed()/run_one_job() runs:
    paused = jobs.pause_job(job["id"], reason="paused after claim")
    assert paused is not None and paused["enabled"] is False and paused["state"] == "paused"

    scheduler.run_one_job(claimed_snapshot, adapters=None, loop=None, verbose=False)

    assert ran == []
    row = executions.get_execution(execution_id)
    assert row is not None
    assert row["status"] == "failed"
    assert "fire claim lost" in (row["error"] or "").lower()

    persisted = jobs.get_job(job["id"])
    assert persisted is not None
    assert persisted["enabled"] is False
    assert persisted["state"] == "paused"
    assert persisted.get("fire_claim") is None
    assert persisted.get("last_run_at") is None
    assert incidents.list_incidents() == []
    assert list((isolated_home / "cron" / "output").rglob("*.md")) == []

    # Direct call with a paused dict and no pre-existing execution_id creates zero execution rows:
    direct_paused = dict(persisted)
    direct_paused.pop("execution_id", None)
    scheduler.run_one_job(direct_paused, adapters=None, loop=None, verbose=False)
    assert ran == []
    assert len(executions.list_executions(job_id=job["id"])) == 1


def test_external_worker_handoff_pending_aborts_when_job_paused_before_adoption(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the gateway spawns an external worker (``handoff_pending=1``) with an enabled job
    payload, and the job is paused on disk during worker cold-start, the worker must refuse
    adoption/execution, release ``fire_claim``, and never execute the script or agent."""
    script_file = isolated_home / "scripts" / "marker.py"
    marker_file = isolated_home / "ran_marker.txt"
    script_file.write_text(
        f"from pathlib import Path\nPath({str(marker_file)!r}).write_text('ran', encoding='utf-8')\nprint('hi')\n",
        encoding="utf-8",
    )

    job = jobs.create_job(
        prompt=None,
        schedule="every 1h",
        name="worker_handoff_paused",
        script="marker.py",
        no_agent=True,
        deliver="local",
    )
    claimed = jobs.claim_job_for_fire(job["id"], return_job=True)
    assert isinstance(claimed, dict)
    exec_rec = executions.create_execution(job["id"], source="builtin")
    claimed["execution_id"] = exec_rec["id"]
    assert executions.mark_execution_handoff_pending(exec_rec["id"]) is not None

    handoff_dir = isolated_home / "cron" / "external-workers"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    payload_path = handoff_dir / f"{exec_rec['id']}.json"
    ack_path = handoff_dir / f"{exec_rec['id']}.ready"
    payload_path.write_text(
        json.dumps(
            {
                "job": claimed,
                "profile_home": str(isolated_home),
                "multiplex_active": False,
            }
        ),
        encoding="utf-8",
    )

    # Pause on disk while handoff_pending=1 (before worker runs payload):
    jobs.pause_job(job["id"], reason="paused during worker cold start")

    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)
    monkeypatch.setattr("hermes_cli.env_loader.hydrate_profile_secret_sources", lambda *_a, **_kw: None)
    monkeypatch.setattr("gateway.run_startup.GatewayStartupMixin._register_config_hooks", lambda *a, **kw: None)

    ok = scheduler._run_external_worker_payload(payload_path, ack_path)
    assert ok is False
    assert not marker_file.exists()

    row = executions.get_execution(exec_rec["id"])
    assert row is not None
    assert row["status"] == "failed"
    assert "fire claim" in (row["error"] or "").lower()

    persisted = jobs.get_job(job["id"])
    assert persisted is not None
    assert persisted["enabled"] is False
    assert persisted["state"] == "paused"
    assert persisted.get("fire_claim") is None
    assert persisted.get("last_run_at") is None


def test_firer_canonical_admission_refuses_paused_job(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Firer-side ``run_canonical_job`` must refuse a job paused/disabled in ``jobs.json``
    before dialing the gateway or writing an admission journal."""
    job = jobs.create_job(
        prompt="Watchdog agent turn",
        schedule="every 1h",
        name="firer_authority_paused",
        deliver="local",
    )
    enabled_snapshot = dict(job)
    jobs.pause_job(job["id"], reason="paused before canonical submit")

    rpc_calls: list[str] = []

    @asynccontextmanager
    async def _fail_if_connected():
        rpc_calls.append("connect")
        raise AssertionError("Paused job must not connect/submit to gateway authority")
        yield

    monkeypatch.setattr(gateway_client, "connect_gateway", _fail_if_connected)
    res_firer = scheduler_authority.run_canonical_job(enabled_snapshot, execution_id="exec_firer_paused")
    assert res_firer[0] is False
    assert rpc_calls == []
    assert "paused" in (res_firer[3] or "").lower()
    assert list((isolated_home / "cron" / "admissions").glob("*.json")) == []


def test_queued_authority_owner_execution_refuses_paused_job(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner-side ``gateway.session_cron.execute`` -> ``cron.scheduler.run_job`` must refuse a job
    that is paused/disabled in ``jobs.json``, even when the authority's frozen session policy
    snapshot still carries ``enabled=True``."""
    prep_calls: list[str] = []

    def _never_prepare_prompt(*_a, **_kw):
        prep_calls.append("prepared")
        raise AssertionError("_prepare_job_prompt / AIAgent must never run for a paused job")

    monkeypatch.setattr(scheduler, "_prepare_job_prompt", _never_prepare_prompt)

    job = jobs.create_job(
        prompt="Watchdog agent turn",
        schedule="every 1h",
        name="queued_authority_paused",
        deliver="local",
    )
    enabled_snapshot = dict(job)
    jobs.pause_job(job["id"], reason="paused while queued in authority")

    owner_run = owner_execution_runner()
    res_owner = owner_run(dict(enabled_snapshot), execution_id="exec_owner_paused")
    assert prep_calls == []
    assert res_owner[0] is False
    assert "paused" in (res_owner[3] or "").lower()


def test_pause_job_clears_queued_manual_trigger_and_never_dispatches(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ``trigger_job()`` queues an immediate run and ``pause_job()`` is called before the tick
    claims it, the queued manual markers are cleared, the original slot is restored, and the tick
    dispatches nothing."""
    ran: list[str] = []
    monkeypatch.setattr(
        scheduler,
        "run_job",
        lambda job, **_kw: (ran.append(job["id"]) or True, "doc", "ok", None),
    )

    job = jobs.create_job(prompt="manual then pause", schedule="every 2h", name="manual_paused", deliver="local")
    original_slot = job["next_run_at"]

    triggered = jobs.trigger_job(job["id"], extra_prompt="adhoc")
    assert triggered is not None
    paused = jobs.pause_job(job["id"], reason="operator cancelled manual run via pause")
    assert paused is not None

    raw = jobs.get_raw_job(job["id"])
    assert raw is not None
    assert raw["enabled"] is False
    assert raw["state"] == "paused"
    assert "manual_run_at" not in raw
    assert "manual_run_restore_at" not in raw
    assert "manual_run_prompt" not in raw
    assert raw["next_run_at"] == original_slot

    assert scheduler.tick(verbose=False, sync=True) == 0
    assert ran == []
    assert executions.list_executions(job_id=job["id"]) == []


def test_reconcile_pending_cancels_queued_and_retires_missing_admissions_for_paused_job(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ``reconcile_pending()`` encounters a journal for an operator-paused job:
    - a ``queued`` (unstarted) authority admission is cancelled and retired without execution;
    - a ``missing`` (never-admitted) journal is retired quietly without fabricating output files,
      incidents, or mutating the paused job's ``last_status`` / ``next_run_at``."""
    job = jobs.create_job(
        prompt="reconcile paused",
        schedule="every 1h",
        name="reconcile_paused",
        deliver="local",
    )
    jobs.pause_job(job["id"], reason="operator paused before reconcile")
    paused_before = jobs.get_job(job["id"])
    assert paused_before is not None

    # Case A: Queued admission on foreign dead firer
    exec_queued = executions.create_execution(job["id"], source="builtin")["id"]
    with executions._transaction() as conn:
        conn.execute(
            "UPDATE executions SET process_id=?, pid=? WHERE id=?",
            ("dead-firer", 999991, exec_queued),
        )
    journal_queued = scheduler_authority.journal_path(job["id"], exec_queued)
    journal_queued.parent.mkdir(parents=True, exist_ok=True)
    journal_queued.write_text(
        json.dumps(
            {
                "params": {"job_id": job["id"], "request_id": exec_queued, "extra_prompt": None},
                "receipt": {"session_id": "sess-q", "admission_id": "adm-q"},
            }
        ),
        encoding="utf-8",
    )

    # Case B: Missing admission on foreign dead firer
    exec_missing = executions.create_execution(job["id"], source="builtin")["id"]
    with executions._transaction() as conn:
        conn.execute(
            "UPDATE executions SET process_id=?, pid=? WHERE id=?",
            ("dead-firer", 999992, exec_missing),
        )
    journal_missing = scheduler_authority.journal_path(job["id"], exec_missing)
    journal_missing.write_text(
        json.dumps(
            {
                "params": {"job_id": job["id"], "request_id": exec_missing, "extra_prompt": None},
                "receipt": None,
            }
        ),
        encoding="utf-8",
    )

    peer_calls: list[tuple[str, dict]] = []

    class _Peer:
        async def rpc(self, method: str, **params):
            peer_calls.append((method, params))
            if method == "cron.recover":
                if params["request_id"] == exec_queued:
                    return {"status": "queued", "session_id": "sess-q", "admission_id": "adm-q", "job": dict(job)}
                return {"status": "missing", "result": None}
            if method == "cron.cancel":
                return {"ok": True}
            raise AssertionError(f"Unexpected RPC {method}")

    @asynccontextmanager
    async def _connected():
        yield _Peer()

    monkeypatch.setattr(gateway_client, "connect_gateway", _connected)

    scheduler_authority.reconcile_pending()

    assert ("cron.cancel", {"session_id": "sess-q", "admission_id": "adm-q"}) in peer_calls
    assert not journal_queued.exists()
    assert not journal_missing.exists()

    row_q = executions.get_execution(exec_queued)
    row_m = executions.get_execution(exec_missing)
    assert row_q is not None and row_q["status"] == "failed" and "fire claim lost" in (row_q["error"] or "").lower()
    assert row_m is not None and row_m["status"] == "failed" and "fire claim lost" in (row_m["error"] or "").lower()

    paused_after = jobs.get_job(job["id"])
    assert paused_after is not None
    assert paused_after["state"] == "paused"
    assert paused_after["enabled"] is False
    assert paused_after["last_status"] is None
    assert paused_after["next_run_at"] == paused_before["next_run_at"]
    assert incidents.list_incidents() == []
    assert list((isolated_home / "cron" / "output").rglob("*.md")) == []
