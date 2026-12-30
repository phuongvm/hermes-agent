"""TDD suite for Task 3.1: deep module ``cron/runtime_state.py``.

Verifies sidecar path derivation, volatile runtime field extraction (including
``repeat.completed`` projection), schema v1 atomic persistence and tolerant loading,
and monotonic ``runtime_paused_at`` / ``runtime_resumed_at`` precedence rules.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

import pytest

from cron.runtime_state import (
    RUNTIME_STATE_FIELDS,
    RUNTIME_STATE_SCHEMA_VERSION,
    job_has_inline_runtime_fields,
    load_runtime_state,
    merge_job_record,
    parse_utc,
    runtime_state_path,
    save_runtime_state_atomic,
    split_job_record,
    stamp_runtime_pause,
    stamp_runtime_resume,
)


REQUIRED_DESIGN_RUNTIME_FIELDS = {
    "next_run_at",
    "last_run_at",
    "last_status",
    "last_error",
    "last_failure",
    "last_dispatch",
    "last_delivery_error",
    "last_delivery_unverified",
    "last_run_silent",
    "failure_streak",
    "fire_claim",
    "run_claim",
    "pending_slot",
    "canonical_completions",
    "manual_run_at",
    "manual_run_prompt",
    "quota_hold_until",
    "quota_hold_reason",
    "retry_state",
    "skip_missed_on_resume",
    "skip_missed_resumed_at",
    "runtime_paused_at",
    "runtime_paused_reason",
    "runtime_resumed_at",
    "runtime_state_override",
    "repeat_completed",
}


def test_runtime_state_path_and_required_field_inventory(tmp_path: Path) -> None:
    jobs_file = tmp_path / "cron" / "jobs.json"
    assert runtime_state_path(jobs_file) == tmp_path / "cron" / "runtime-state.json"
    assert RUNTIME_STATE_SCHEMA_VERSION == 1
    assert REQUIRED_DESIGN_RUNTIME_FIELDS.issubset(RUNTIME_STATE_FIELDS)


def test_split_and_merge_separate_volatile_fields_and_project_repeat_completed() -> None:
    full_job = {
        "id": "job-alpha",
        "name": "Daily Watchdog",
        "prompt": "Run pregate check",
        "schedule": {"kind": "cron", "expr": "0 7 * * *", "display": "0 7 * * *"},
        "schedule_display": "0 7 * * *",
        "repeat": {"times": 5, "completed": 3},
        "enabled": True,
        "state": "scheduled",
        "paused_at": None,
        "paused_reason": None,
        "deliver": "local",
        "include_workspace_context": False,
        "next_run_at": "2026-12-31T00:00:00+00:00",
        "last_run_at": "2026-12-30T00:00:00+00:00",
        "last_status": "ok",
        "last_error": None,
        "last_failure": {"at": "2026-12-28T00:00:00+00:00", "detail": "timeout"},
        "last_dispatch": {"at": "2026-12-30T00:00:00+00:00", "lateness_s": 1.2},
        "last_delivery_error": None,
        "last_delivery_unverified": None,
        "last_run_silent": True,
        "failure_streak": 0,
        "fire_claim": None,
        "canonical_completions": ["exec-1"],
    }

    assert job_has_inline_runtime_fields(full_job) is True
    declarative, runtime = split_job_record(full_job)
    assert job_has_inline_runtime_fields(declarative) is False

    # Original input dict is never mutated in place.
    assert full_job["repeat"] == {"times": 5, "completed": 3}
    assert "next_run_at" in full_job

    # Declarative half retains authored config and repeat.times, with zero runtime churn keys.
    assert declarative["id"] == "job-alpha"
    assert declarative["name"] == "Daily Watchdog"
    assert declarative["include_workspace_context"] is False
    assert declarative["repeat"] == {"times": 5}
    for key in RUNTIME_STATE_FIELDS:
        assert key not in declarative

    # Runtime half holds volatile fields + projected repeat_completed.
    assert runtime["repeat_completed"] == 3
    assert runtime["next_run_at"] == "2026-12-31T00:00:00+00:00"
    assert runtime["last_status"] == "ok"
    assert runtime["last_failure"] == {"at": "2026-12-28T00:00:00+00:00", "detail": "timeout"}
    assert runtime["canonical_completions"] == ["exec-1"]

    # Round-trip merge reconstructs the full job shape without leaking top-level repeat_completed.
    merged = merge_job_record(declarative, runtime)
    assert "repeat_completed" not in merged
    assert merged == full_job


def test_split_drops_popped_volatile_keys_while_preserving_prev_monotonic_metadata() -> None:
    prev_runtime = {
        "next_run_at": "2026-12-30T01:00:00+00:00",
        "pending_slot": {"scheduled_at": "2026-12-30T00:00:00+00:00"},
        "manual_run_at": "2026-12-30T00:05:00+00:00",
        "quota_hold_until": "2026-12-30T02:00:00+00:00",
        "repeat_completed": 4,
        "runtime_paused_at": "2026-12-29T00:00:00+00:00",
        "runtime_resumed_at": "2026-12-29T01:00:00+00:00",
        "runtime_state_override": "scheduled",
    }
    in_memory_after_pops = {
        "id": "job-popped",
        "name": "Popped Keys",
        "schedule": {"kind": "interval", "minutes": 60},
        "repeat": {"times": None},
        "enabled": True,
        "state": "scheduled",
        "next_run_at": "2026-12-30T03:00:00+00:00",
    }

    _decl, runtime = split_job_record(in_memory_after_pops, prev_runtime=prev_runtime)

    assert "pending_slot" not in runtime
    assert "manual_run_at" not in runtime
    assert "quota_hold_until" not in runtime
    assert runtime["repeat_completed"] == 4
    assert runtime["runtime_paused_at"] == "2026-12-29T00:00:00+00:00"
    assert runtime["runtime_resumed_at"] == "2026-12-29T01:00:00+00:00"
    assert runtime["runtime_state_override"] == "scheduled"


@pytest.mark.parametrize(
    ("paused_at", "resumed_at", "should_stay_paused"),
    [
        ("2026-12-29T07:31:57+07:00", None, True),
        ("2026-12-29T00:31:57+00:00", "2026-12-29T00:31:57+00:00", True),
        ("2026-12-29T07:31:57+07:00", "2026-12-29T00:31:56Z", True),
        ("2026-12-29T00:31:57+00:00", "2026-12-29T00:31:57.000001+00:00", False),
    ],
)
def test_monotonic_pause_precedence_defeats_stale_git_rollback(
    paused_at: str,
    resumed_at: str | None,
    should_stay_paused: bool,
) -> None:
    # Simulate a stale Git checkout of jobs.json claiming the job is enabled & scheduled.
    stale_git_declarative = {
        "id": "a23531e9d8d6",
        "name": "Watchdog Sync",
        "prompt": "sync",
        "schedule": {"kind": "cron", "expr": "15 15 * * *"},
        "repeat": {"times": None},
        "enabled": True,
        "state": "scheduled",
        "paused_at": None,
        "paused_reason": None,
        "pending_slot": {"scheduled_at": "2026-12-25T15:15:00+07:00"},
    }
    sidecar_runtime: dict[str, object] = {
        "runtime_state_override": "paused",
        "runtime_paused_at": paused_at,
        "runtime_paused_reason": "circuit-breaker auto-disabled",
        "next_run_at": "2026-12-25T15:15:00+07:00",
    }
    if resumed_at is not None:
        sidecar_runtime["runtime_resumed_at"] = resumed_at

    merged = merge_job_record(stale_git_declarative, sidecar_runtime)

    if should_stay_paused:
        assert merged["enabled"] is False
        assert merged["state"] == "paused"
        assert merged["paused_at"] == paused_at
        assert merged["paused_reason"] == "circuit-breaker auto-disabled"
        assert "pending_slot" not in merged
    else:
        assert merged["enabled"] is True
        assert merged["state"] == "scheduled"


def test_stamp_runtime_resume_and_repause_are_strictly_monotonic_under_frozen_or_skewed_clock() -> None:
    frozen = "2026-12-30T12:00:00+00:00"
    job: dict[str, object] = {"id": "j-clock", "enabled": False, "state": "paused"}

    stamp_runtime_pause(job, now_iso=frozen, reason="freeze-1")
    assert job["runtime_state_override"] == "paused"
    assert job["runtime_paused_at"] == frozen
    assert job["runtime_paused_reason"] == "freeze-1"

    # Resume with a skewed EARLIER clock still stamps runtime_resumed_at == paused_at + 1us.
    earlier = (datetime.fromisoformat(frozen) - timedelta(seconds=5)).isoformat()
    stamp_runtime_resume(job, now_iso=earlier)
    assert job["runtime_state_override"] == "scheduled"
    resumed_dt = parse_utc(job["runtime_resumed_at"])
    paused_dt = parse_utc(job["runtime_paused_at"])
    assert resumed_dt is not None and paused_dt is not None
    assert resumed_dt == paused_dt + timedelta(microseconds=1)

    # Re-pausing while the clock is still at `frozen` advances runtime_paused_at >= runtime_resumed_at.
    stamp_runtime_pause(job, now_iso=frozen, reason="freeze-2")
    repaused_dt = parse_utc(job["runtime_paused_at"])
    assert repaused_dt is not None and repaused_dt >= resumed_dt

    merged_after_rollback = merge_job_record(
        {"id": "j-clock", "enabled": True, "state": "scheduled", "paused_at": None},
        split_job_record(job)[1],
    )
    assert merged_after_rollback["enabled"] is False
    assert merged_after_rollback["state"] == "paused"
    assert merged_after_rollback["paused_reason"] == "freeze-2"


def test_half_paused_and_terminal_completed_records_preserve_lifecycle_semantics() -> None:
    # Half-paused (enabled=True + state="paused") must NOT prematurely set runtime_state_override="paused"
    # before due-scan _self_disable_half_paused runs.
    half_paused = {
        "id": "half-1",
        "enabled": True,
        "state": "paused",
        "paused_at": "2026-12-30T00:00:00+00:00",
    }
    decl, rt = split_job_record(half_paused)
    assert rt.get("runtime_state_override") != "paused"
    merged_half = merge_job_record(decl, rt)
    assert merged_half["enabled"] is True

    # Completed one-shot clears any prior paused override so it renders state="completed".
    completed = {
        "id": "done-1",
        "enabled": False,
        "state": "completed",
        "runtime_state_override": "paused",
        "runtime_paused_at": "2026-12-29T00:00:00+00:00",
    }
    decl_done, rt_done = split_job_record(completed)
    assert rt_done["runtime_state_override"] == "completed"
    merged_done = merge_job_record(decl_done, rt_done)
    assert merged_done["state"] == "completed"
    assert merged_done["enabled"] is False


def test_load_and_save_runtime_state_atomic_schema_v1_and_corruption_tolerance(
    tmp_path: Path,
) -> None:
    cron_dir = tmp_path / "cron"
    cron_dir.mkdir(parents=True)
    sidecar = runtime_state_path(cron_dir / "jobs.json")

    # Missing file -> {}
    assert load_runtime_state(sidecar) == {}

    now_iso = "2026-12-30T12:34:56+00:00"
    state_by_id = {
        "job-1": {
            "next_run_at": "2026-12-30T13:00:00+00:00",
            "last_status": "ok",
            "last_error": "日本語 🎉",
            "repeat_completed": 2,
        }
    }
    save_runtime_state_atomic(sidecar, state_by_id, now_iso=now_iso)

    assert sidecar.is_file()
    assert list(cron_dir.glob("*.tmp")) == []

    raw_doc = json.loads(sidecar.read_text(encoding="utf-8"))
    assert raw_doc == {
        "schema_version": 1,
        "updated_at": now_iso,
        "jobs": state_by_id,
    }
    assert "日本語 🎉" in sidecar.read_text(encoding="utf-8")
    assert load_runtime_state(sidecar) == state_by_id

    # Staging failure cleans up temp and leaves existing sidecar untouched.
    def _boom_stage(*_args, **_kwargs):
        raise OSError("simulated full disk")

    with pytest.raises(OSError, match="simulated full disk"):
        save_runtime_state_atomic(
            sidecar,
            {"job-1": {"last_status": "error"}},
            now_iso="2026-12-30T14:00:00+00:00",
            _stage_fn=_boom_stage,
        )
    assert load_runtime_state(sidecar) == state_by_id
    assert list(cron_dir.glob("*.tmp")) == []

    # UTF-8 BOM accepted.
    sidecar.write_bytes(b"\xef\xbb\xbf" + json.dumps(raw_doc).encode("utf-8"))
    assert load_runtime_state(sidecar) == state_by_id

    # Corrupt or malformed payloads degrade cleanly to {}.
    for bad_text in ("{corrupt json", "[]", json.dumps({"schema_version": 1, "jobs": ["bad"]})):
        sidecar.write_text(bad_text, encoding="utf-8")
        assert load_runtime_state(sidecar) == {}
