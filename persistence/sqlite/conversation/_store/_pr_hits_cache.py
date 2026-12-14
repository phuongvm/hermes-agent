"""Bounded LRU cache for ``find_pr_url_messages`` keyed by session ``transcript_revision`` & counters."""

from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sql_common import _placeholders

_PR_HITS_CACHE_MAX = 4096
_SQLITE_VAR_CHUNK = 900
_CACHE_LOCK = threading.Lock()
_CACHE_GEN = 0

# Key: ((resolved_db_path, st_dev, st_ino), session_id)
# Value: (version_tuple, tuple[(msg_id, session_id, content), ...])
_PR_HITS_LRU: OrderedDict[
    tuple[tuple[str, int, int], str],
    tuple[tuple[int, int, int, int], tuple[tuple[int, str, str], ...]],
] = OrderedDict()


def clear_pr_hits_cache() -> None:
    """Clear all cached per-session PR-URL scan entries."""
    global _CACHE_GEN
    with _CACHE_LOCK:
        _CACHE_GEN += 1
        _PR_HITS_LRU.clear()


def _db_file_identity(holder: StoreHolder) -> Optional[tuple[str, int, int]]:
    raw_path = getattr(holder, "db_path", None)
    if not raw_path or str(raw_path) == ":memory:":
        return None
    try:
        path = Path(raw_path)
        st = path.stat()
        if st.st_size <= 0:
            return None
        return (str(path.resolve()), int(st.st_dev), int(st.st_ino))
    except OSError:
        return None


def invalidate_session_pr_hits(holder: StoreHolder, session_id: Optional[str] = None) -> None:
    """Invalidate cached PR hits for *session_id* (or the whole DB file when ``session_id`` is None)."""
    global _CACHE_GEN
    identity = _db_file_identity(holder)
    with _CACHE_LOCK:
        _CACHE_GEN += 1
        if identity is None:
            _PR_HITS_LRU.clear()
            return
        if session_id is not None:
            _PR_HITS_LRU.pop((identity, str(session_id)), None)
            return
        for key in [k for k in _PR_HITS_LRU if k[0] == identity]:
            _PR_HITS_LRU.pop(key, None)


def _uncached_scan_conn(conn, ids: list[str]) -> list[tuple[int, str, str]]:
    out: list[tuple[int, str, str]] = []
    for start in range(0, len(ids), _SQLITE_VAR_CHUNK):
        chunk = ids[start : start + _SQLITE_VAR_CHUNK]
        rows = conn.execute(
            f"SELECT id, session_id, content FROM messages "
            f"WHERE session_id IN ({_placeholders(chunk)}) "
            "AND role = 'tool' AND content LIKE '%/pull/%' "
            "ORDER BY id ASC",
            chunk,
        ).fetchall()
        for row in rows:
            out.append((int(row[0]), str(row[1]), row[2]))
    return out


def _read_session_versions(conn, ids: list[str]) -> dict[str, tuple[int, int, int, int]]:
    versions: dict[str, tuple[int, int, int, int]] = {}
    for start in range(0, len(ids), _SQLITE_VAR_CHUNK):
        chunk = ids[start : start + _SQLITE_VAR_CHUNK]
        rows = conn.execute(
            "SELECT id, transcript_revision, message_count, tool_call_count, rewind_count "
            f"FROM sessions WHERE id IN ({_placeholders(chunk)})",
            chunk,
        ).fetchall()
        for row in rows:
            versions[str(row[0])] = (
                int(row[1] or 0),
                int(row[2] or 0),
                int(row[3] or 0),
                int(row[4] or 0),
            )
    return versions


def _partition_cached_and_missing(
    identity: tuple[str, int, int],
    unique_ids: list[str],
    versions: dict[str, tuple[int, int, int, int]],
) -> tuple[list[tuple[int, str, str]], list[str], int]:
    collected: list[tuple[int, str, str]] = []
    to_scan: list[str] = []
    with _CACHE_LOCK:
        start_gen = _CACHE_GEN
        for sid in unique_ids:
            ver = versions.get(sid)
            cache_key = (identity, sid)
            cached = _PR_HITS_LRU.get(cache_key) if ver is not None else None
            if cached is not None and cached[0] == ver:
                _PR_HITS_LRU.move_to_end(cache_key)
                collected.extend(cached[1])
            else:
                to_scan.append(sid)
    return collected, to_scan, start_gen


def _store_scanned_hits(
    identity: tuple[str, int, int],
    start_gen: int,
    to_scan: list[str],
    versions: dict[str, tuple[int, int, int, int]],
    scanned_rows: list[tuple[int, str, str]],
) -> None:
    grouped: dict[str, list[tuple[int, str, str]]] = {sid: [] for sid in to_scan}
    for hit in scanned_rows:
        if hit[1] in grouped:
            grouped[hit[1]].append(hit)
    with _CACHE_LOCK:
        if _CACHE_GEN != start_gen:
            return
        for sid in to_scan:
            cache_key = (identity, sid)
            ver = versions.get(sid)
            if ver is None:
                _PR_HITS_LRU.pop(cache_key, None)
                continue
            _PR_HITS_LRU[cache_key] = (ver, tuple(grouped[sid]))
            _PR_HITS_LRU.move_to_end(cache_key)
        while len(_PR_HITS_LRU) > _PR_HITS_CACHE_MAX:
            _PR_HITS_LRU.popitem(last=False)


def find_pr_url_messages_cached(holder: StoreHolder, session_ids: list[str]) -> list[dict[str, Any]]:
    """Return tool-message PR URL candidates ordered by ``messages.id ASC``, caching per session."""
    unique_ids = list(dict.fromkeys(str(s) for s in session_ids if s))
    if not unique_ids:
        return []

    identity = _db_file_identity(holder)
    with holder._read_ctx() as conn:
        if identity is None or conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'trigger' "
            "AND name = 'messages_transcript_revision_update' LIMIT 1"
        ).fetchone() is None:
            rows = _uncached_scan_conn(conn, unique_ids)
            rows.sort(key=lambda item: item[0])
            return [{"session_id": sid, "content": content} for _mid, sid, content in rows]

        versions = _read_session_versions(conn, unique_ids)
        collected, to_scan, start_gen = _partition_cached_and_missing(identity, unique_ids, versions)
        if to_scan:
            scanned = _uncached_scan_conn(conn, to_scan)
            collected.extend(scanned)
            _store_scanned_hits(identity, start_gen, to_scan, versions, scanned)

    collected.sort(key=lambda item: item[0])
    return [{"session_id": sid, "content": content} for _mid, sid, content in collected]
