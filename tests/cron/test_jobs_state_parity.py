"""Hermetic TDD suite for Task 1.4: atomic enabled + state + paused_at parity in merge_job_update()."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from cron import jobs as cron_jobs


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
    assert Path(cron_jobs.__file__).resolve().is_relative_to(WORKTREE_ROOT)


def _init_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    (home / "cron").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _assert_lifecycle_parity(record: dict, *, expected_paused: bool) -> None:
    if expected_paused:
        assert record["enabled"] is False
        assert record["state"] == "paused"
        assert bool(record.get("paused_at")) is True
        assert cron_jobs.effective_job_state(record) == "paused"
        assert cron_jobs.is_job_runnable(record) is False
    else:
        assert record["enabled"] is True
        assert record["state"] == "scheduled"
        assert record.get("paused_at") is None
        assert cron_jobs.effective_job_state(record) == "scheduled"
        assert cron_jobs.is_job_runnable(record) is True
        assert bool(record.get("next_run_at")) is True


@pytest.mark.parametrize("pause_state", ["paused", "PAUSED", "disabled"])
def test_state_only_pause_and_resume_synchronize_enabled_and_paused_at_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pause_state: str
):
    _init_store(tmp_path, monkeypatch)
    created = cron_jobs.create_job(prompt="Watchdog sync", schedule="15 3 * * *", name="sync-watchdog")
    _assert_lifecycle_parity(created, expected_paused=False)

    # State-only pause (without explicit "enabled" or "paused_at")
    paused = cron_jobs.update_job(created["id"], {"state": pause_state})
    assert paused is not None
    _assert_lifecycle_parity(paused, expected_paused=True)

    raw_paused = next(j for j in cron_jobs.load_jobs() if j["id"] == created["id"])
    _assert_lifecycle_parity(raw_paused, expected_paused=True)

    # State-only resume (without explicit "enabled" or "paused_at")
    resumed = cron_jobs.update_job(created["id"], {"state": "scheduled"})
    assert resumed is not None
    _assert_lifecycle_parity(resumed, expected_paused=False)
    assert resumed.get("paused_reason") is None

    raw_resumed = next(j for j in cron_jobs.load_jobs() if j["id"] == created["id"])
    _assert_lifecycle_parity(raw_resumed, expected_paused=False)


def test_enabled_only_pause_and_resume_synchronize_state_and_paused_at_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _init_store(tmp_path, monkeypatch)
    created = cron_jobs.create_job(prompt="Daily audit", schedule="0 6 * * *", name="daily-audit")
    original_slot = created["next_run_at"]

    disabled = cron_jobs.update_job(created["id"], {"enabled": False})
    assert disabled is not None
    _assert_lifecycle_parity(disabled, expected_paused=True)
    raw_disabled = next(j for j in cron_jobs.load_jobs() if j["id"] == created["id"])
    _assert_lifecycle_parity(raw_disabled, expected_paused=True)

    reenabled = cron_jobs.update_job(created["id"], {"enabled": True})
    assert reenabled is not None
    _assert_lifecycle_parity(reenabled, expected_paused=False)
    assert reenabled["next_run_at"] == original_slot
    raw_reenabled = next(j for j in cron_jobs.load_jobs() if j["id"] == created["id"])
    _assert_lifecycle_parity(raw_reenabled, expected_paused=False)


def test_paired_updates_fill_or_clear_paused_at_and_reject_explicit_contradictions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _init_store(tmp_path, monkeypatch)
    job = cron_jobs.create_job(prompt="Paired check", schedule="0 * * * *")

    # Paired pause omitting paused_at still stamps paused_at
    paused = cron_jobs.update_job(job["id"], {"enabled": False, "state": "paused"})
    assert paused is not None
    _assert_lifecycle_parity(paused, expected_paused=True)

    # Paired resume omitting paused_at clears prior paused_at so _has_pause_marker is False!
    resumed = cron_jobs.update_job(job["id"], {"enabled": True, "state": "scheduled"})
    assert resumed is not None
    _assert_lifecycle_parity(resumed, expected_paused=False)

    # Explicit contradictions in the same update payload fail closed
    stored = next(j for j in cron_jobs.load_jobs() if j["id"] == job["id"])
    with pytest.raises(ValueError, match="enabled|paused|contradict"):
        cron_jobs.merge_job_update(stored, {"enabled": True, "state": "paused"})
    with pytest.raises(ValueError, match="enabled|disabled|contradict"):
        cron_jobs.merge_job_update(stored, {"enabled": True, "state": "disabled"})
    with pytest.raises(ValueError, match="enabled|scheduled|contradict"):
        cron_jobs.merge_job_update(stored, {"enabled": False, "state": "scheduled"})
    with pytest.raises(ValueError, match="paused_at|enabled|contradict"):
        cron_jobs.merge_job_update(stored, {"enabled": True, "paused_at": "2026-12-29T12:00:00+00:00"})


def test_terminal_completed_oneshot_cannot_be_reactivated_by_enabled_or_state_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _init_store(tmp_path, monkeypatch)
    oneshot = cron_jobs.create_job(prompt="One-shot", schedule="in 30m", repeat=1)
    cron_jobs.mark_job_run(oneshot["id"], success=True)

    finished = cron_jobs.get_job(oneshot["id"])
    assert finished is not None and finished["state"] == "completed"

    with pytest.raises(ValueError, match="terminal"):
        cron_jobs.update_job(oneshot["id"], {"enabled": True})
    with pytest.raises(ValueError, match="terminal"):
        cron_jobs.update_job(oneshot["id"], {"state": "scheduled"})
