"""Platform-entry normalization and stale-writer GC for ``gateway_state.json``."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import os
from typing import Any


def _is_live_platform_writer(
    entry: Any,
    *,
    current_pid: int,
    pid_exists: Callable[[int], bool],
) -> bool:
    """True when a persisted ``platforms`` entry carries a live ``writer_pid``."""
    if not isinstance(entry, dict):
        return False
    raw_pid = entry.get("writer_pid")
    if raw_pid is None or isinstance(raw_pid, bool):
        return False
    try:
        writer_pid = int(raw_pid)
    except (TypeError, ValueError):
        return False
    if writer_pid <= 0:
        return False
    return writer_pid == current_pid or bool(pid_exists(writer_pid))


def _purge_stale_platform_entries(
    platforms: dict[str, Any],
    *,
    current_pid: int,
    pid_exists: Callable[[int], bool],
    keep_platforms: Iterable[str] = (),
) -> dict[str, Any]:
    """Drop ghost ``platforms`` entries whose ``writer_pid`` is missing or dead."""
    keep = set(keep_platforms)
    return {
        key: value
        for key, value in platforms.items()
        if key in keep
        or _is_live_platform_writer(value, current_pid=current_pid, pid_exists=pid_exists)
    }


def prepare_runtime_platforms(
    platforms: Any,
    *,
    gateway_state: Any,
    current_pid: int,
    clear_profile_platforms: bool = False,
    drop_profile_platforms: str | None = None,
    keep_platforms: Iterable[str] = (),
    pid_exists: Callable[[int], bool],
) -> dict[str, Any]:
    """Normalize ``payload["platforms"]``, purging ghost writers on ``starting`` and dropping cleared profiles."""
    result: dict[str, Any] = dict(platforms) if isinstance(platforms, dict) else {}
    keep = set(keep_platforms)
    if gateway_state == "starting":
        result = _purge_stale_platform_entries(
            result,
            current_pid=current_pid,
            pid_exists=pid_exists,
            keep_platforms=keep,
        )
    if clear_profile_platforms or drop_profile_platforms:
        drop_prefix = f"{drop_profile_platforms}:" if drop_profile_platforms else None
        result = {
            k: v
            for k, v in result.items()
            if not isinstance(k, str)
            or ":" not in k
            or (drop_prefix is not None and not k.startswith(drop_prefix))
            or k in keep
        }
    return result


def merge_runtime_status_over_on_disk(
    existing: Any,
    payload: dict[str, Any],
    *,
    pid_exists: Callable[[int], bool],
) -> dict[str, Any]:
    """Lay ``payload`` over on-disk ``existing`` while preserving operator ``desired_state``."""
    if not isinstance(existing, dict):
        return payload
    merged = {**existing, **{key: value for key, value in payload.items() if key != "desired_state"}}
    if payload.get("gateway_state") == "starting" and "platforms" not in payload:
        raw_pid = payload.get("pid")
        current_pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else os.getpid()
        on_disk_platforms = existing.get("platforms")
        merged["platforms"] = (
            _purge_stale_platform_entries(
                on_disk_platforms,
                current_pid=current_pid,
                pid_exists=pid_exists,
            )
            if isinstance(on_disk_platforms, dict)
            else {}
        )
    return merged
