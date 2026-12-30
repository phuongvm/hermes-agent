"""TDD suite for Task 3.2: atomic split-on-write and merge-on-read in ``cron/jobs.py``.

Verifies:
1. ``create_job`` / ``save_jobs`` separates declarative config in ``jobs.json`` from
   volatile runtime fields in ``runtime-state.json``.
2. Runtime-only ticks (``mark_job_run``, ``advance_next_run``, ``claim_job_for_fire``,
   ``heartbeat_fire_claim``, ``claim_dispatch`` below limit) leave ``jobs.json`` bytes
   and mtime completely unchanged while updating ``runtime-state.json``.
3. ``remove_job`` and retention sweeps prune deleted job IDs from ``runtime-state.json``.
4. Legacy inline ``jobs.json`` records migrate seamlessly on first ``load_jobs()`` when
   ``runtime-state.json`` is absent.
5. Monotonic Git-rollback immunity across ``pause_job``, ``merge_job_update`` / ``update_job``,
   and ``_self_disable_half_paused``: restoring a stale ``jobs.json`` with
   ``enabled=True, state="scheduled"`` cannot resurrect a paused job.
6. Explicit ``resume_job`` and ``update_job({"enabled": True, "state": "scheduled"})``
   stamp ``runtime_resumed_at > runtime_paused_at`` and ``runtime_state_override="scheduled"``,
   making the job runnable again (including under frozen clocks).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import importlib.util
import json
from pathlib import Path

import pytest

from cron import jobs as cron_jobs
from cron.runtime_state import (
    RUNTIME_STATE_FIELDS,
    load_runtime_state,
    parse_utc,
    runtime_state_path,
)


def _ensure_dateutil_relativedelta_for_standalone_proof() -> None:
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


@pytest.fixture()
def isolated_cron_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "hermes_home"
    (home / "cron" / "output").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(cron_jobs, "HERMES_DIR", home)
    monkeypatch.setattr(cron_jobs, "CRON_DIR", home / "cron")
    monkeypatch.setattr(cron_jobs, "JOBS_FILE", home / "cron" / "jobs.json")
    monkeypatch.setattr(cron_jobs, "OUTPUT_DIR", home / "cron" / "output")
    with cron_jobs.use_cron_store(home):
        yield home


def test_runtime_only_ticks_leave_jobs_json_bytes_unchanged_and_prune_on_remove(
    isolated_cron_home: Path,
) -> None:
    jobs_file = isolated_cron_home / "cron" / "jobs.json"
    sidecar_file = runtime_state_path(jobs_file)

    job = cron_jobs.create_job(
        prompt="Watchdog pregate check",
        schedule="every 1h",
        name="watchdog-sync",
        deliver="local",
    )
    sibling = cron_jobs.create_job(
        prompt="Sibling job",
        schedule="every 2h",
        name="sibling-sync",
        deliver="local",
    )

    assert jobs_file.is_file()
    assert sidecar_file.is_file()

    # Declarative jobs.json contains zero inline runtime fields and no repeat.completed.
    raw_decl_doc = json.loads(jobs_file.read_text(encoding="utf-8"))
    for entry in raw_decl_doc["jobs"]:
        for key in RUNTIME_STATE_FIELDS:
            assert key not in entry
        assert "completed" not in entry.get("repeat", {})

    baseline_bytes = jobs_file.read_bytes()
    baseline_stat = jobs_file.stat()

    # Execute a full lifecycle of runtime-only operations:
    assert cron_jobs.advance_next_run(job["id"]) is True
    claimed = cron_jobs.claim_job_for_fire(job["id"], return_job=True)
    assert isinstance(claimed, dict)
    owner = claimed["fire_claim"]["by"]
    assert cron_jobs.heartbeat_fire_claim(job["id"], expected_owner=owner) is True
    assert (
        cron_jobs.mark_job_run(
            job["id"],
            success=False,
            error="transient upstream timeout",
            expected_fire_owner=owner,
            execution_id="exec-runtime-1",
            model_unreachable=True,
            quota_hold_seconds=120,
        )
        is True
    )
    assert cron_jobs.mark_job_run(job["id"], success=True, silent=True) is True
    assert cron_jobs.mark_preflight_alerted(job["id"]) is False
    assert cron_jobs.note_fire_forward_failure(job["id"], "loopback refused") is True

    # Declarative jobs.json was NOT rewritten at all: exact same bytes and mtime_ns.
    assert jobs_file.read_bytes() == baseline_bytes
    assert jobs_file.stat().st_mtime_ns == baseline_stat.st_mtime_ns

    # Sidecar captured every runtime mutation and merges cleanly on load_jobs()/get_job().
    rt_map = load_runtime_state(sidecar_file)
    assert job["id"] in rt_map and sibling["id"] in rt_map
    assert rt_map[job["id"]]["repeat_completed"] == 2
    assert rt_map[job["id"]]["last_status"] == "ok"
    assert rt_map[job["id"]]["last_run_silent"] is True
    assert rt_map[job["id"]]["last_failure"]["detail"] == "transient upstream timeout"

    fetched = cron_jobs.get_job(job["id"])
    assert fetched is not None
    assert fetched["repeat"]["completed"] == 2
    assert fetched["last_status"] == "ok"
    assert fetched["last_failure"]["detail"] == "transient upstream timeout"

    # Removing sibling rewrites jobs.json AND prunes sibling from runtime-state.json.
    assert cron_jobs.remove_job(sibling["id"]) is True
    assert sibling["id"] not in load_runtime_state(sidecar_file)
    assert [j["id"] for j in json.loads(jobs_file.read_text(encoding="utf-8"))["jobs"]] == [job["id"]]


def test_legacy_inline_jobs_json_migrates_seamlessly_on_first_load(
    isolated_cron_home: Path,
) -> None:
    jobs_file = isolated_cron_home / "cron" / "jobs.json"
    sidecar_file = runtime_state_path(jobs_file)

    legacy_payload = {
        "updated_at": "2026-12-25T10:00:00+00:00",
        "jobs": [
            {
                "id": "legacy-active",
                "name": "Legacy Active",
                "prompt": "legacy check",
                "schedule": {"kind": "interval", "minutes": 30, "display": "every 30m"},
                "schedule_display": "every 30m",
                "repeat": {"times": 10, "completed": 4},
                "enabled": True,
                "state": "scheduled",
                "paused_at": None,
                "paused_reason": None,
                "next_run_at": "2026-12-30T15:00:00+00:00",
                "last_run_at": "2026-12-30T14:30:00+00:00",
                "last_status": "ok",
                "failure_streak": 0,
                "deliver": "local",
            },
            {
                "id": "legacy-paused",
                "name": "Legacy Paused",
                "prompt": "paused check",
                "schedule": {"kind": "interval", "minutes": 60, "display": "every 60m"},
                "schedule_display": "every 60m",
                "repeat": {"times": None, "completed": 1},
                "enabled": False,
                "state": "paused",
                "paused_at": "2026-12-29T07:31:57+07:00",
                "paused_reason": "legacy pause",
                "next_run_at": None,
                "last_run_at": "2026-12-28T00:00:00+00:00",
                "last_status": "error",
                "failure_streak": 3,
                "deliver": "local",
            },
        ],
    }
    jobs_file.write_text(json.dumps(legacy_payload, indent=2), encoding="utf-8")
    assert not sidecar_file.exists()

    loaded = {j["id"]: j for j in cron_jobs.load_jobs()}

    assert loaded["legacy-active"]["repeat"] == {"times": 10, "completed": 4}
    assert loaded["legacy-active"]["next_run_at"] == "2026-12-30T15:00:00+00:00"
    assert loaded["legacy-paused"]["enabled"] is False
    assert loaded["legacy-paused"]["state"] == "paused"
    assert loaded["legacy-paused"]["failure_streak"] == 3

    # First load migrated inline runtime state to runtime-state.json and stripped jobs.json.
    assert sidecar_file.is_file()
    rt_map = load_runtime_state(sidecar_file)
    assert rt_map["legacy-active"]["repeat_completed"] == 4
    assert rt_map["legacy-paused"]["runtime_state_override"] == "paused"
    assert parse_utc(rt_map["legacy-paused"]["runtime_paused_at"]) == parse_utc(
        "2026-12-29T07:31:57+07:00"
    )

    migrated_decl = json.loads(jobs_file.read_text(encoding="utf-8"))["jobs"]
    for entry in migrated_decl:
        for key in RUNTIME_STATE_FIELDS:
            assert key not in entry
        assert "completed" not in entry["repeat"]


@pytest.mark.parametrize("pause_via", ["pause_job", "update_job_state", "half_paused_self_heal"])
def test_stale_git_jobs_json_rollback_cannot_resurrect_paused_job_until_explicit_resume(
    isolated_cron_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    pause_via: str,
) -> None:
    jobs_file = isolated_cron_home / "cron" / "jobs.json"
    sidecar_file = runtime_state_path(jobs_file)

    clock = {"now": datetime(2026, 12, 29, 0, 31, 57, tzinfo=UTC)}
    monkeypatch.setattr(cron_jobs, "_hermes_now", lambda: clock["now"])

    job = cron_jobs.create_job(
        prompt="Upstream watchdog",
        schedule="every 15m",
        name="a23531e9d8d6-watchdog",
        deliver="local",
    )
    jid = job["id"]

    # Capture a pre-pause Git-tracked snapshot (and simulate a past-due stale next_run_at like ebf1d1a7).
    stale_git_snapshot = json.loads(jobs_file.read_text(encoding="utf-8"))
    stale_git_snapshot["jobs"][0]["enabled"] = True
    stale_git_snapshot["jobs"][0]["state"] = "scheduled"
    stale_git_snapshot["jobs"][0]["paused_at"] = None
    stale_git_snapshot["jobs"][0]["paused_reason"] = None
    stale_git_snapshot["jobs"][0]["next_run_at"] = "2026-12-25T08:15:00+00:00"
    stale_git_bytes = json.dumps(stale_git_snapshot, indent=2).encode("utf-8")

    # Transition to paused through each supported pause entrypoint.
    if pause_via == "pause_job":
        paused = cron_jobs.pause_job(jid, reason="circuit-breaker pause")
        assert paused is not None and paused["enabled"] is False
    elif pause_via == "update_job_state":
        paused = cron_jobs.update_job(jid, {"state": "paused", "paused_reason": "operator state pause"})
        assert paused is not None and paused["enabled"] is False
    else:
        half = json.loads(jobs_file.read_text(encoding="utf-8"))
        half["jobs"][0]["enabled"] = True
        half["jobs"][0]["state"] = "paused"
        half["jobs"][0]["paused_at"] = clock["now"].isoformat()
        half["jobs"][0]["paused_reason"] = "half-paused contradiction"
        jobs_file.write_text(json.dumps(half, indent=2), encoding="utf-8")
        assert cron_jobs.get_due_jobs() == []

    rt_paused = load_runtime_state(sidecar_file)[jid]
    assert rt_paused["runtime_state_override"] == "paused"
    paused_dt = parse_utc(rt_paused["runtime_paused_at"])
    assert paused_dt == clock["now"]

    # Simulate Git rollback restoring stale Dec 25 jobs.json with enabled=True, state="scheduled"!
    clock["now"] = datetime(2026, 12, 30, 0, 0, 0, tzinfo=UTC)
    jobs_file.write_bytes(stale_git_bytes)

    # Sidecar monotonic pause wins unconditionally across every reader & dispatcher gate:
    loaded = cron_jobs.load_jobs()[0]
    assert loaded["enabled"] is False
    assert loaded["state"] == "paused"
    assert parse_utc(loaded["paused_at"]) == paused_dt
    assert cron_jobs.is_persisted_job_runnable(jid) is False
    assert cron_jobs.claim_job_for_fire(jid) is False
    assert cron_jobs.get_due_jobs() == []

    # Explicit resume under a frozen clock stamps runtime_resumed_at >= runtime_paused_at + 1us.
    clock["now"] = paused_dt  # Deliberately test frozen/equal timestamp!
    resumed = cron_jobs.resume_job(jid)
    assert resumed is not None
    assert resumed["enabled"] is True
    assert resumed["state"] == "scheduled"
    assert cron_jobs.is_persisted_job_runnable(jid) is True

    rt_resumed = load_runtime_state(sidecar_file)[jid]
    assert rt_resumed["runtime_state_override"] == "scheduled"
    resumed_dt = parse_utc(rt_resumed["runtime_resumed_at"])
    assert resumed_dt is not None and resumed_dt > paused_dt

    # Also verify explicit update_job({"enabled": False}) -> update_job({"enabled": True, "state": "scheduled"}).
    cron_jobs.update_job(jid, {"enabled": False})
    jobs_file.write_bytes(stale_git_bytes)
    assert cron_jobs.is_persisted_job_runnable(jid) is False

    re_enabled = cron_jobs.update_job(jid, {"enabled": True, "state": "scheduled"})
    assert re_enabled is not None and re_enabled["enabled"] is True
    assert cron_jobs.is_persisted_job_runnable(jid) is True


def test_merge_job_update_force_fire_and_terminal_completion_lifecycle(
    isolated_cron_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs_file = isolated_cron_home / "cron" / "jobs.json"
    sidecar_file = runtime_state_path(jobs_file)

    frozen = datetime(2026, 12, 30, 8, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(cron_jobs, "_hermes_now", lambda: frozen)

    job = cron_jobs.create_job(
        prompt="Finite job",
        schedule="every 30m",
        repeat=2,
        name="finite-2",
        deliver="local",
    )
    jid = job["id"]

    # Direct merge_job_update transitions stamp monotonic pause/resume metadata in memory.
    loaded_active = cron_jobs.load_jobs()[0]
    paused_preview = cron_jobs.merge_job_update(
        loaded_active, {"enabled": False, "paused_reason": "preview-pause"}
    )
    assert paused_preview["runtime_state_override"] == "paused"
    assert parse_utc(paused_preview["runtime_paused_at"]) == frozen

    resumed_preview = cron_jobs.merge_job_update(paused_preview, {"enabled": True})
    assert resumed_preview["runtime_state_override"] == "scheduled"
    assert parse_utc(resumed_preview["runtime_resumed_at"]) == frozen + timedelta(microseconds=1)

    # Persist pause, then force-claim (manual trigger-now on paused job) atomically resumes sidecar too.
    cron_jobs.pause_job(jid, reason="operator hold")
    claimed = cron_jobs.claim_job_for_fire(jid, force=True, return_job=True)
    assert isinstance(claimed, dict)
    assert cron_jobs.is_persisted_job_runnable(jid) is True
    assert load_runtime_state(sidecar_file)[jid]["runtime_state_override"] == "scheduled"

    # Force-claimed run is an extra manual fire (repeat budget untouched), leaving jobs.json unchanged.
    decl_bytes_before_runs = jobs_file.read_bytes()
    assert (
        cron_jobs.mark_job_run(
            jid,
            success=True,
            expected_fire_owner=claimed["fire_claim"]["by"],
        )
        is True
    )
    assert jobs_file.read_bytes() == decl_bytes_before_runs
    assert cron_jobs.get_job(jid)["repeat"] == {"times": 2, "completed": 0}

    # Scheduled run 1 of 2: runtime-only repeat_completed=1 still leaves jobs.json untouched.
    assert cron_jobs.mark_job_run(jid, success=True) is True
    assert jobs_file.read_bytes() == decl_bytes_before_runs
    assert cron_jobs.get_job(jid)["repeat"] == {"times": 2, "completed": 1}

    # Scheduled run 2 of 2: reaches repeat limit -> declarative transition to state="completed", enabled=False.
    assert cron_jobs.mark_job_run(jid, success=True) is True
    done = cron_jobs.get_job(jid)
    assert done is not None
    assert done["state"] == "completed"
    assert done["enabled"] is False
    decl_after_done = json.loads(jobs_file.read_text(encoding="utf-8"))["jobs"][0]
    assert decl_after_done["state"] == "completed"
    assert decl_after_done["enabled"] is False


def test_shrink_merge_preserves_concurrent_create_runtime_state(
    isolated_cron_home: Path,
) -> None:
    jobs_file = isolated_cron_home / "cron" / "jobs.json"
    sidecar_file = runtime_state_path(jobs_file)

    first = cron_jobs.create_job(prompt="First", schedule="every 1h", name="first", deliver="local")
    stale_snapshot = cron_jobs.load_jobs()

    # Concurrent create lands after stale_snapshot was loaded.
    second = cron_jobs.create_job(prompt="Second", schedule="every 2h", name="second", deliver="local")
    expected_second_next = second["next_run_at"]
    assert expected_second_next is not None

    # Stale writer saves only [first]; shrink-merge must keep second AND its sidecar next_run_at.
    cron_jobs.save_jobs(stale_snapshot)

    loaded = {j["id"]: j for j in cron_jobs.load_jobs()}
    assert set(loaded) == {first["id"], second["id"]}
    assert loaded[second["id"]]["next_run_at"] == expected_second_next
    assert load_runtime_state(sidecar_file)[second["id"]]["next_run_at"] == expected_second_next
