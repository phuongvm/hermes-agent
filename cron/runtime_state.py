"""Untracked cron runtime state sidecar (``<cron_dir>/runtime-state.json``).

Separates volatile scheduler execution churn and monotonic pause/resume overrides
from Git-tracked declarative ``cron/jobs.json`` (Policy-A) so routine ticks do not
dirty Git checkouts and stale ``jobs.json`` rollbacks cannot resurrect paused jobs.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Callable, Collection, Mapping, Optional

from hermes_constants import mkdir_under_hermes_home
from utils import atomic_replace, fsync_directory, mkstemp_beside

logger = logging.getLogger(__name__)

RUNTIME_STATE_SCHEMA_VERSION = 1
RUNTIME_STATE_FILENAME = "runtime-state.json"
REPEAT_COMPLETED_KEY = "repeat_completed"

_MONOTONIC_OVERRIDE_FIELDS: frozenset[str] = frozenset(
    {
        "runtime_paused_at",
        "runtime_paused_reason",
        "runtime_resumed_at",
        "runtime_state_override",
    }
)

RUNTIME_STATE_FIELDS: frozenset[str] = frozenset(
    {
        "next_run_at",
        "last_run_at",
        "last_status",
        "last_error",
        "last_failure",
        "last_dispatch",
        "last_delivery_error",
        "last_delivery_unverified",
        "last_delivery_queued",
        "last_run_silent",
        "last_fire_error",
        "preflight_alerted",
        "monitor_state",
        "failure_streak",
        "fire_claim",
        "run_claim",
        "pending_slot",
        "canonical_completions",
        "manual_run_at",
        "manual_run_prompt",
        "manual_run_restore_at",
        "extra_slot",
        "quota_hold_until",
        "quota_hold_reason",
        "quota_hold_cron_expr",
        "retry_state",
        "unreachable_retry",
        "skip_missed_on_resume",
        "skip_missed_resumed_at",
        "runtime_paused_at",
        "runtime_paused_reason",
        "runtime_resumed_at",
        "runtime_state_override",
        REPEAT_COMPLETED_KEY,
    }
)

_TOP_LEVEL_RUNTIME_FIELDS: frozenset[str] = RUNTIME_STATE_FIELDS - {REPEAT_COMPLETED_KEY}
_VOLATILE_RUNTIME_FIELDS: frozenset[str] = _TOP_LEVEL_RUNTIME_FIELDS - _MONOTONIC_OVERRIDE_FIELDS

_READ_PERMISSION_RETRIES = 5
_READ_RETRY_MIN_DELAY_S = 0.010
_READ_RETRY_MAX_DELAY_S = 0.050


def runtime_state_path(jobs_file: Path) -> Path:
    """Return the sibling ``runtime-state.json`` path for *jobs_file*."""
    return Path(jobs_file).parent / RUNTIME_STATE_FILENAME


def parse_utc(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 string or ``datetime`` into a timezone-aware UTC ``datetime``."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _normalize_completed(value: Any) -> int:
    """Coerce ``repeat.completed`` / ``repeat_completed`` to a non-negative integer."""
    if type(value) is int and value >= 0:
        return value
    try:
        return max(int(value), 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _is_enabled_flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in {"", "false", "0", "no", "off", "disabled", "paused"}
    return bool(value)


def job_has_inline_runtime_fields(job: Mapping[str, Any]) -> bool:
    """Return True if *job* (as stored in ``jobs.json``) still carries inline runtime fields."""
    if any(k in job for k in RUNTIME_STATE_FIELDS):
        return True
    rep = job.get("repeat")
    return isinstance(rep, Mapping) and "completed" in rep


def stamp_runtime_pause(
    job: dict[str, Any],
    *,
    now_iso: Optional[str] = None,
    reason: Optional[str] = None,
) -> dict[str, Any]:
    """Stamp monotonic sidecar pause metadata onto *job* in place."""
    paused_dt = parse_utc(now_iso) or parse_utc(job.get("paused_at")) or datetime.now(UTC)
    prev_resumed_dt = parse_utc(job.get("runtime_resumed_at"))
    if prev_resumed_dt is not None:
        paused_dt = max(paused_dt, prev_resumed_dt)
    paused_utc_iso = paused_dt.isoformat()
    effective_reason = reason if reason is not None else job.get("paused_reason")
    job["paused_at"] = paused_utc_iso
    job["runtime_state_override"] = "paused"
    job["runtime_paused_at"] = paused_utc_iso
    job["runtime_paused_reason"] = effective_reason
    return job


def stamp_runtime_resume(
    job: dict[str, Any],
    *,
    now_iso: Optional[str] = None,
) -> dict[str, Any]:
    """Stamp monotonic sidecar resume metadata strictly newer than any prior pause."""
    resumed_dt = parse_utc(now_iso) or datetime.now(UTC)
    prev_paused_dt = parse_utc(job.get("runtime_paused_at")) or parse_utc(job.get("paused_at"))
    if prev_paused_dt is not None:
        resumed_dt = max(resumed_dt, prev_paused_dt + timedelta(microseconds=1))
    job["runtime_state_override"] = "scheduled"
    job["runtime_resumed_at"] = resumed_dt.isoformat()
    return job


def _reconcile_monotonic_override(
    declarative: Mapping[str, Any],
    runtime: dict[str, Any],
    prev_runtime: Optional[Mapping[str, Any]],
) -> None:
    """Keep monotonic pause/resume stamps coherent across splits and direct saves."""
    if prev_runtime:
        for key in _MONOTONIC_OVERRIDE_FIELDS:
            if key not in runtime and key in prev_runtime:
                runtime[key] = prev_runtime[key]

    enabled = _is_enabled_flag(declarative.get("enabled", True))
    state_lower = str(declarative.get("state") or "").strip().lower()
    decl_paused_dt = parse_utc(declarative.get("paused_at"))

    if state_lower == "completed" and not enabled:
        if runtime.get("runtime_state_override") == "paused":
            runtime["runtime_state_override"] = "completed"
        return

    if not enabled and state_lower in {"paused", "disabled"}:
        # Ensure paused records always carry an authoritative monotonic runtime pause stamp.
        paused_dt = parse_utc(runtime.get("runtime_paused_at")) or decl_paused_dt
        if paused_dt is None:
            paused_dt = datetime.now(UTC)
        resumed_dt = parse_utc(runtime.get("runtime_resumed_at"))
        if resumed_dt is not None:
            paused_dt = max(paused_dt, resumed_dt)
        runtime["runtime_state_override"] = "paused"
        runtime["runtime_paused_at"] = paused_dt.isoformat()
        if "runtime_paused_reason" not in runtime or declarative.get("paused_reason") is not None:
            runtime["runtime_paused_reason"] = declarative.get("paused_reason")
        return

    if enabled and state_lower in {"", "scheduled", "active"} and decl_paused_dt is None:
        if runtime.get("runtime_state_override") == "paused":
            prev_paused_dt = parse_utc(runtime.get("runtime_paused_at"))
            resumed_dt = parse_utc(runtime.get("runtime_resumed_at")) or datetime.now(UTC)
            if prev_paused_dt is not None and resumed_dt <= prev_paused_dt:
                resumed_dt = prev_paused_dt + timedelta(microseconds=1)
            runtime["runtime_state_override"] = "scheduled"
            runtime["runtime_resumed_at"] = resumed_dt.isoformat()
        elif runtime.get("runtime_state_override") == "scheduled":
            prev_paused_dt = parse_utc(runtime.get("runtime_paused_at"))
            resumed_dt = parse_utc(runtime.get("runtime_resumed_at"))
            if prev_paused_dt is not None and (resumed_dt is None or resumed_dt <= prev_paused_dt):
                runtime["runtime_resumed_at"] = (prev_paused_dt + timedelta(microseconds=1)).isoformat()


def split_job_record(
    job: dict[str, Any],
    *,
    prev_runtime: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split a merged *job* record into ``(declarative_record, runtime_record)`` without mutating *job*."""
    declarative: dict[str, Any] = {}
    runtime: dict[str, Any] = {}

    for key, value in job.items():
        if key == REPEAT_COMPLETED_KEY:
            runtime[REPEAT_COMPLETED_KEY] = _normalize_completed(value)
        elif key in _VOLATILE_RUNTIME_FIELDS or key in _MONOTONIC_OVERRIDE_FIELDS:
            runtime[key] = value
        elif key == "repeat" and isinstance(value, dict):
            rep_copy = dict(value)
            if "completed" in rep_copy:
                runtime[REPEAT_COMPLETED_KEY] = _normalize_completed(rep_copy.pop("completed"))
            elif prev_runtime and REPEAT_COMPLETED_KEY in prev_runtime:
                runtime[REPEAT_COMPLETED_KEY] = _normalize_completed(prev_runtime[REPEAT_COMPLETED_KEY])
            declarative["repeat"] = rep_copy
        else:
            declarative[key] = value

    _reconcile_monotonic_override(declarative, runtime, prev_runtime)
    if (
        not _is_enabled_flag(declarative.get("enabled", True))
        and str(declarative.get("state") or "").strip().lower() in {"paused", "disabled"}
        and runtime.get("runtime_state_override") == "paused"
        and runtime.get("runtime_paused_at")
        and declarative.get("paused_at")
    ):
        declarative["paused_at"] = runtime["runtime_paused_at"]

    return declarative, runtime


def _runtime_pause_wins(runtime: Mapping[str, Any]) -> Optional[str]:
    """Return canonical ``runtime_paused_at`` when sidecar monotonic pause wins, else ``None``."""
    if runtime.get("runtime_state_override") != "paused":
        return None
    paused_raw = runtime.get("runtime_paused_at")
    paused_dt = parse_utc(paused_raw)
    if paused_dt is None:
        return None
    resumed_dt = parse_utc(runtime.get("runtime_resumed_at"))
    if resumed_dt is None or paused_dt >= resumed_dt:
        return paused_raw if isinstance(paused_raw, str) and paused_raw.strip() else paused_dt.isoformat()
    return None


def merge_job_record(
    declarative: dict[str, Any],
    runtime: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge declarative ``jobs.json`` fields with sidecar *runtime* state and apply pause precedence."""
    merged = dict(declarative)
    merged.pop(REPEAT_COMPLETED_KEY, None)
    rt = runtime if isinstance(runtime, Mapping) else {}

    rep = merged.get("repeat")
    if isinstance(rep, dict):
        rep_copy = dict(rep)
        if REPEAT_COMPLETED_KEY in rt:
            rep_copy["completed"] = _normalize_completed(rt[REPEAT_COMPLETED_KEY])
        elif "completed" in rep_copy:
            rep_copy["completed"] = _normalize_completed(rep_copy["completed"])
        else:
            rep_copy["completed"] = 0
        merged["repeat"] = rep_copy

    for key in _TOP_LEVEL_RUNTIME_FIELDS:
        if key in rt:
            merged[key] = rt[key]

    authoritative_paused_at = _runtime_pause_wins(rt)
    if authoritative_paused_at is not None:
        merged["enabled"] = False
        merged["state"] = "paused"
        merged["paused_at"] = authoritative_paused_at
        merged["paused_reason"] = rt.get("runtime_paused_reason") or merged.get("paused_reason")
        merged.pop("pending_slot", None)

    return merged


def merge_loaded_jobs(
    jobs: list[dict[str, Any]],
    sidecar_file: Path,
    *,
    repaired_completed_ids: Collection[str] = (),
) -> tuple[list[dict[str, Any]], bool]:
    """Merge ``jobs.json`` records with *sidecar_file*; return ``(merged_jobs, needs_migration)``."""
    sidecar_exists = sidecar_file.exists()
    runtime_by_id = load_runtime_state(sidecar_file) if sidecar_exists else {}
    has_legacy_inline = any(job_has_inline_runtime_fields(j) for j in jobs)
    repaired_set = set(repaired_completed_ids)

    merged_jobs: list[dict[str, Any]] = []
    for job in jobs:
        jid = str(job.get("id") or "")
        rt = runtime_by_id.get(jid) if jid else None
        if jid in repaired_set and isinstance(rt, dict) and REPEAT_COMPLETED_KEY in rt:
            rt = {k: v for k, v in rt.items() if k != REPEAT_COMPLETED_KEY}
        merged_jobs.append(merge_job_record(job, rt))

    return merged_jobs, (not sidecar_exists) and has_legacy_inline


def split_jobs_for_save(
    jobs: list[dict[str, Any]],
    sidecar_file: Path,
    *,
    removed_ids: Optional[Collection[str]] = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Split in-memory *jobs* into ``(declarative_jobs, runtime_by_id)``, pruning *removed_ids*."""
    prev_runtime_by_id = load_runtime_state(sidecar_file)
    removed_set = {str(i) for i in (removed_ids or ()) if i}
    declarative_jobs: list[dict[str, Any]] = []
    runtime_by_id: dict[str, dict[str, Any]] = {}

    for item in jobs:
        if not isinstance(item, dict):
            continue
        jid = str(item.get("id") or "")
        prev_rt = prev_runtime_by_id.get(jid) if (jid and jid not in removed_set) else None
        decl, rt = split_job_record(item, prev_runtime=prev_rt)
        declarative_jobs.append(decl)
        if jid and jid not in removed_set:
            runtime_by_id[jid] = rt

    return declarative_jobs, runtime_by_id


def sync_update_runtime_override(
    job: Mapping[str, Any],
    updates: Mapping[str, Any],
    updated: dict[str, Any],
    *,
    now_iso: str,
) -> None:
    """Stamp monotonic sidecar pause/resume metadata when *updates* changes lifecycle state."""
    lifecycle_keys = {"enabled", "state", "paused_at"}
    if not (lifecycle_keys | {"paused_reason"}).intersection(updates):
        return
    enabled = _is_enabled_flag(updated.get("enabled", True))
    state = updated.get("state")
    if not enabled and state == "paused":
        if lifecycle_keys.intersection(updates) or job.get("runtime_state_override") != "paused":
            stamp_runtime_pause(
                updated,
                now_iso=updated.get("paused_at") or now_iso,
                reason=updated.get("paused_reason"),
            )
        else:
            updated["runtime_paused_reason"] = updated.get("paused_reason")
    elif enabled and state == "scheduled" and lifecycle_keys.intersection(updates):
        stamp_runtime_resume(updated, now_iso=now_iso)


def _read_text_with_retries(path: Path) -> str:
    for attempt in range(_READ_PERMISSION_RETRIES + 1):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                return f.read()
        except PermissionError:
            if attempt >= _READ_PERMISSION_RETRIES:
                raise
            delay = min(_READ_RETRY_MIN_DELAY_S * (2 ** attempt), _READ_RETRY_MAX_DELAY_S)
            time.sleep(delay)
    raise AssertionError("unreachable")


def load_runtime_state(path: Path) -> dict[str, dict[str, Any]]:
    """Load per-job runtime state map from *path*; tolerant of missing or malformed sidecar (-> ``{}``)."""
    sidecar = Path(path)
    if not sidecar.exists():
        return {}
    try:
        raw = _read_text_with_retries(sidecar)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = json.loads(raw, strict=False)
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable cron runtime-state sidecar %s: %s", sidecar, exc)
        return {}

    if not isinstance(data, dict):
        logger.warning(
            "Ignoring malformed cron runtime-state sidecar %s: expected object, got %s",
            sidecar,
            type(data).__name__,
        )
        return {}

    jobs_map = data.get("jobs")
    if not isinstance(jobs_map, dict):
        if "jobs" in data or "schema_version" in data:
            logger.warning("Ignoring malformed 'jobs' map in cron runtime-state sidecar %s", sidecar)
            return {}
        jobs_map = data

    result: dict[str, dict[str, Any]] = {}
    for job_id, state in jobs_map.items():
        if job_id and isinstance(state, dict):
            result[str(job_id)] = dict(state)
    return result


def _secure_sidecar_file(path: Path, stat_before: Optional[os.stat_result]) -> None:
    with contextlib.suppress(ImportError, OSError):
        from hermes_cli.config import _secure_file as _shared_secure_file

        _shared_secure_file(path)
    if stat_before is None or os.name != "posix":
        return
    geteuid = getattr(os, "geteuid", None)
    getegid = getattr(os, "getegid", None)
    if geteuid is None or getegid is None:
        return
    with contextlib.suppress(OSError):
        euid = geteuid()
        if euid == 0 and (stat_before.st_uid, stat_before.st_gid) != (euid, getegid()):
            os.chown(path, stat_before.st_uid, stat_before.st_gid)


def _stage_sidecar_payload(path: Path, payload: dict[str, Any], *, prefix: str = ".runtime_state_") -> str:
    fd, tmp_path = mkstemp_beside(path, suffix=".tmp", prefix=prefix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise
    return tmp_path


def save_runtime_state_atomic(
    path: Path,
    state_by_id: dict[str, dict[str, Any]],
    *,
    now_iso: str,
    _stage_fn: Optional[Callable[..., str]] = None,
) -> None:
    """Atomically write schema v1 ``runtime-state.json`` (temp beside + fsync + replace + dir fsync)."""
    sidecar = Path(path)
    if not sidecar.parent.exists():
        mkdir_under_hermes_home(sidecar.parent)

    stat_before: Optional[os.stat_result] = None
    for probe in (sidecar, sidecar.parent):
        with contextlib.suppress(OSError):
            stat_before = os.stat(probe)
            break

    payload = {
        "schema_version": RUNTIME_STATE_SCHEMA_VERSION,
        "updated_at": now_iso,
        "jobs": {
            str(job_id): dict(state)
            for job_id, state in (state_by_id or {}).items()
            if job_id and isinstance(state, Mapping)
        },
    }

    stage = _stage_fn or _stage_sidecar_payload
    tmp_path: Optional[str] = None
    try:
        tmp_path = stage(sidecar, payload, prefix=".runtime_state_")
        replaced = Path(atomic_replace(tmp_path, sidecar))
        tmp_path = None
        fsync_directory(replaced.parent)
        _secure_sidecar_file(sidecar, stat_before)
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
        raise
