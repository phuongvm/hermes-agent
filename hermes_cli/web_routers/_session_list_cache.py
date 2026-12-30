"""Revision-aware ``state.db`` fingerprint and per-profile PR-scan memoization for web routers.

``state.db-wal`` grows on every background heartbeat, lease renewal, and transcript turn, which
changes the raw file/WAL stat fingerprint even when no session-list projection column moved.
Probing ``state_meta['sessions_list_revision']`` (maintained by ``sessions_list_revision_*``
triggers) only when the raw file/WAL stat actually changes keeps unchanged files at 0 SQLite
opens while ignoring non-session WAL noise.
"""

from __future__ import annotations

import copy
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

from hermes_cli.sqlite_safe_read import connect_tracked
from storage_errors import is_sqlite_lock_error

_STATE_FP_MAX_ENTRIES = 256
_STATE_FP_WAL_COALESCE_S = 2.0
_STATE_FP_LOCK = threading.Lock()
_STATE_FP_MEMO: OrderedDict[str, tuple[Any, Any, float]] = OrderedDict()
_STATE_FP_GEN = 0

_PROFILE_PR_MAX_ENTRIES = 128
_PROFILE_PR_IDS_CAP = 4096
_PROFILE_PR_LOCK = threading.Lock()
_PROFILE_PR_CACHE: OrderedDict[tuple[str, Any], OrderedDict[str, Optional[dict[str, Any]]]] = (
    OrderedDict()
)
_PROFILE_PR_GEN = 0


def clear_session_list_caches() -> None:
    """Clear memoized ``state.db`` revision fingerprints and per-profile PR hit maps."""
    global _STATE_FP_GEN, _PROFILE_PR_GEN
    with _STATE_FP_LOCK:
        _STATE_FP_GEN += 1
        _STATE_FP_MEMO.clear()
    with _PROFILE_PR_LOCK:
        _PROFILE_PR_GEN += 1
        _PROFILE_PR_CACHE.clear()


def _probe_state_db_revision(db_path: Path, raw_fp: Any) -> tuple[bool, Any]:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        with closing(
            connect_tracked(uri, tracking_path=db_path, uri=True, timeout=0.2)
        ) as conn:
            has_trigger = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'trigger' "
                "AND name = 'sessions_list_revision_update' LIMIT 1"
            ).fetchone()
            has_meta = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'state_meta' LIMIT 1"
            ).fetchone()
            if has_trigger is None or has_meta is None:
                return True, raw_fp
            row = conn.execute(
                "SELECT value FROM state_meta WHERE key = 'sessions_list_revision' LIMIT 1"
            ).fetchone()
            val = int(row[0]) if (row is not None and row[0] is not None) else 0
            return True, (raw_fp[0][0], raw_fp[0][1], "rev", val)
    except sqlite3.OperationalError as exc:
        return (not is_sqlite_lock_error(exc)), raw_fp
    except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
        return True, raw_fp


def _sidebar_state_db_fingerprint(db_path: Path) -> Any:
    """Return a revision-backed fingerprint for ``state.db``; falls back to raw stat/WAL tuple.

    WAL-only stat changes (``main_fp`` unchanged) are coalesced for ``_STATE_FP_WAL_COALESCE_S``
    (2.0s monotonic) so continuous heartbeat/turn WAL appends do not trigger a SQLite open per poll.
    """
    from hermes_cli.web_routers import profiles as profiles_routes

    raw_fp = profiles_routes._sidebar_db_fingerprint(db_path)
    main_fp = raw_fp[0] if isinstance(raw_fp, tuple) and raw_fp else None
    if main_fp is None or (isinstance(main_fp, tuple) and len(main_fp) > 2 and main_fp[2] == 0):
        return raw_fp

    key = str(db_path)
    now_mono = time.monotonic()
    with _STATE_FP_LOCK:
        start_gen = _STATE_FP_GEN
        cached = _STATE_FP_MEMO.get(key)
        if cached is not None:
            cached_raw_fp, cached_state_fp, last_probe_mono = cached
            if cached_raw_fp == raw_fp:
                _STATE_FP_MEMO.move_to_end(key)
                return cached_state_fp
            if (
                isinstance(cached_raw_fp, tuple)
                and cached_raw_fp
                and cached_raw_fp[0] == main_fp
                and (now_mono - last_probe_mono) < _STATE_FP_WAL_COALESCE_S
            ):
                _STATE_FP_MEMO.move_to_end(key)
                return cached_state_fp

    should_memoize, state_fp = _probe_state_db_revision(db_path, raw_fp)
    if should_memoize:
        probed_mono = time.monotonic()
        with _STATE_FP_LOCK:
            if _STATE_FP_GEN == start_gen:
                _STATE_FP_MEMO[key] = (raw_fp, state_fp, probed_mono)
                _STATE_FP_MEMO.move_to_end(key)
                while len(_STATE_FP_MEMO) > _STATE_FP_MAX_ENTRIES:
                    _STATE_FP_MEMO.popitem(last=False)
    return state_fp


def profile_pr_cache_lookup(
    db_path: Path, state_fp: Any, wanted: list[str]
) -> tuple[dict[str, dict[str, Any]], list[str], int]:
    """Return ``(cached_hits, missing_ids, generation)`` for ``(str(db_path), state_fp)``."""
    cache_key = (str(db_path), state_fp)
    hits: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    with _PROFILE_PR_LOCK:
        gen = _PROFILE_PR_GEN
        per_session = _PROFILE_PR_CACHE.get(cache_key)
        if per_session is None:
            return {}, list(wanted), gen
        _PROFILE_PR_CACHE.move_to_end(cache_key)
        for sid in wanted:
            if sid not in per_session:
                missing.append(sid)
                continue
            cached_val = per_session[sid]
            per_session.move_to_end(sid)
            if cached_val is not None:
                hits[sid] = copy.deepcopy(cached_val)
    return hits, missing, gen


def profile_pr_cache_store(
    db_path: Path,
    state_fp: Any,
    start_gen: int,
    scanned_ids: list[str],
    found_for_profile: dict[str, dict[str, Any]],
) -> None:
    """Record PR scan outcomes (including ``None`` for 0-hit sessions) under ``(str(db_path), state_fp)``."""
    db_str = str(db_path)
    cache_key = (db_str, state_fp)
    with _PROFILE_PR_LOCK:
        if _PROFILE_PR_GEN != start_gen:
            return
        for stale_key in [k for k in _PROFILE_PR_CACHE if k[0] == db_str and k[1] != state_fp]:
            _PROFILE_PR_CACHE.pop(stale_key, None)
        per_session = _PROFILE_PR_CACHE.get(cache_key)
        if per_session is None:
            per_session = OrderedDict()
            _PROFILE_PR_CACHE[cache_key] = per_session
        _PROFILE_PR_CACHE.move_to_end(cache_key)
        for sid in scanned_ids:
            val = found_for_profile.get(sid)
            per_session[sid] = copy.deepcopy(val) if val is not None else None
            per_session.move_to_end(sid)
        while len(per_session) > _PROFILE_PR_IDS_CAP:
            per_session.popitem(last=False)
        while len(_PROFILE_PR_CACHE) > _PROFILE_PR_MAX_ENTRIES:
            _PROFILE_PR_CACHE.popitem(last=False)
