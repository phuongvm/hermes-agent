"""Runtime-bound API storage selection; borrowed stores are never adapter-owned. Without a runtime the adapter caches
one storage interface handle per profile home and closes it. An authority's handle for the API and webhook doors:
:func:`authority_store`."""
import asyncio
import contextlib
import hashlib
import json
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Optional
from weakref import WeakKeyDictionary

from aiohttp import web

from hermes_cli.sqlite_safe_read import connect_tracked
from storage_errors import is_sqlite_lock_error

_API_SESSIONS_TTL_S = 2.0
_API_SESSIONS_CACHE_MAX = 128
_API_FP_MEMO_MAX = 256

_api_sessions_lock = threading.Lock()
_api_sessions_gen = 0
_api_sessions_cache: OrderedDict[tuple[Any, ...], tuple[bytes, str, float, int]] = OrderedDict()
_api_in_flight: WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[Any, ...], asyncio.Task[tuple[bytes, str]]]
] = WeakKeyDictionary()

_api_fp_lock = threading.Lock()
_api_fp_gen = 0
_api_fp_memo: OrderedDict[str, tuple[Any, Any]] = OrderedDict()


def invalidate_api_sessions_cache() -> None:
    """Invalidate cached ``GET /api/sessions`` snapshots and revision fingerprints."""
    global _api_sessions_gen, _api_fp_gen
    with _api_sessions_lock:
        _api_sessions_gen += 1
        _api_sessions_cache.clear()
    with _api_fp_lock:
        _api_fp_gen += 1
        _api_fp_memo.clear()


def _stat_fp(path: Path) -> Optional[tuple[int, int, int, int, int]]:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _raw_db_fp(db_path: Path) -> tuple[Any, Any]:
    wal_fp = _stat_fp(Path(f"{db_path}-wal"))
    if wal_fp is not None and wal_fp[2] == 0:
        wal_fp = None
    return (_stat_fp(db_path), wal_fp)


def _probe_api_db_revision(db_path: Path, raw_fp: tuple[Any, Any]) -> tuple[bool, Any]:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        with closing(connect_tracked(uri, tracking_path=db_path, uri=True, timeout=0.2)) as conn:
            has_trigger = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'trigger' "
                "AND name = 'sessions_list_revision_update' LIMIT 1"
            ).fetchone()
            has_meta = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'state_meta' LIMIT 1"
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


def _resolve_api_store_fp(store: Any) -> tuple[str, Any]:
    from persistence_assembly import store_location

    scope = getattr(store, "scope", None)
    db_path = store_location(scope) if scope is not None else None
    if db_path is None:
        return f"mem:{id(store)}", None
    raw_fp = _raw_db_fp(db_path)
    if raw_fp[0] is None or raw_fp[0][2] == 0:
        return str(db_path), raw_fp
    key = str(db_path)
    with _api_fp_lock:
        start_gen = _api_fp_gen
        cached = _api_fp_memo.get(key)
        if cached is not None and cached[0] == raw_fp:
            _api_fp_memo.move_to_end(key)
            return key, cached[1]
    should_memoize, state_fp = _probe_api_db_revision(db_path, raw_fp)
    if should_memoize:
        with _api_fp_lock:
            if _api_fp_gen == start_gen:
                _api_fp_memo[key] = (raw_fp, state_fp)
                _api_fp_memo.move_to_end(key)
                while len(_api_fp_memo) > _API_FP_MEMO_MAX:
                    _api_fp_memo.popitem(last=False)
    return key, state_fp


def selected_session_db(adapter, home):
    from gateway.session_authorities import authority_for_home
    # Only a home this runtime reserved has a store here; a multiplex route alone is not proof.
    authority = authority_for_home(adapter.gateway_runner, home)
    if authority is None:
        return None
    with adapter._session_db_cache_lock:
        if adapter._session_db_cache_closed:
            return None
    return authority.persistence


def forked_messages(rows):
    """The live *rows* as a fork writes them. The fork has no archived originals to show in place of a
    model-only join of replies, so it shows the join."""
    from persistence.conversation.messages import NewMessage
    from session_rules.turns import MODEL_ONLY_DISPLAY_METADATA_KEY
    messages = [row.as_wire_row() for row in rows]
    for message in messages:
        if message.get("role") == "assistant" and isinstance(metadata := message.get("display_metadata"), dict):
            message["display_metadata"] = {
                key: value for key, value in metadata.items() if key != MODEL_ONLY_DISPLAY_METADATA_KEY} or None
    return [NewMessage.from_live(message) for message in messages]


def adapter_persistence(adapter, home=None):
    """The storage interface handle for the store ``_ensure_store`` answers for ``home`` (the active profile home
    when None): the reserving authority's under a runtime, else the adapter's cached handle, or its explicit
    ``_session_db`` override when that is a handle; :func:`close_cached_stores` closes the adapter's. None without a
    store or beside an override that is not a handle."""
    if home is None:
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
    if adapter.gateway_runner is not None:
        from gateway.session_authorities import authority_for_home
        authority = authority_for_home(adapter.gateway_runner, home)
        with adapter._session_db_cache_lock:
            if adapter._session_db_cache_closed:
                return None
        return getattr(authority, "persistence", None)
    override = adapter._session_db
    if override is None:
        with adapter._session_db_cache_lock:
            return None if adapter._session_db_cache_closed else adapter._home_stores.get(str(home))
    from persistence_assembly import Persistence
    with adapter._session_db_cache_lock:
        if adapter._session_db_cache_closed:
            return None
    return override if isinstance(override, Persistence) else None


def authority_store(authority):
    """*authority*'s storage interface handle (``authority_persistence``); without one, the store failure
    (``StoreUnavailable``) its callers already answer for an unreadable store."""
    from gateway.session_persistence import authority_persistence
    store = authority_persistence(authority)
    if store is None:
        from persistence import StoreUnavailable
        raise StoreUnavailable("the authority has no storage interface handle")
    return store


def delete_session(store, session_id, sessions_dir) -> bool:
    """Hard-delete *session_id* with its local lineage and delegate children (``SessionWriteGuarded`` while a target
    holds a live lease), then run the post-delete work: hook, retired media, transcript files under *sessions_dir*.
    True when a row was removed."""
    from gateway.session_ingress_media import native_inputs_root
    from session_retention import after_sessions_removed
    removed = store.sessions.delete(session_id, refuse_guarded=True, media_root=str(native_inputs_root()))
    after_sessions_removed(store, store.scope.profile_dir, removed, reason="delete", primary=session_id,
                           sessions_dir=sessions_dir)
    invalidate_api_sessions_cache()
    return bool(removed)


async def set_session_archived(adapter, store, session_id, archived) -> None:
    """Archive or restore *session_id*'s lineage. An archive parks the viewers attached to the live
    conversation (``park_viewers``; a restore unparks them), then runs the ``on_session_delete`` hook
    over the rows it hid."""
    from gateway.platforms.api_server_drain import drain_gate
    from gateway.session_authorities import authority_for_home
    from gateway.session_viewer_close import park_viewers, unpark_viewers
    from session_retention import emit_session_deleted
    gate = drain_gate(adapter)
    authority = authority_for_home(adapter.gateway_runner, store.scope.profile_dir)
    owner = None if authority is None else await gate.to_thread(store.bindings.lineage_owner, session_id)
    change = await store.aio.sessions.set_archived(session_id, archived)
    if authority is not None and archived:
        park_viewers(authority, owner, announce=True)
    elif authority is not None:
        unpark_viewers(authority, owner)
    await gate.to_thread(emit_session_deleted, store.scope.profile_dir, change.archived_ids, reason="archive",
                         primary=session_id)


def close_cached_stores(adapter) -> None:
    """Close the storage interface handles ``adapter``'s profile cache holds."""
    invalidate_api_sessions_cache()
    with adapter._session_db_cache_lock:
        adapter._session_db_cache_closed = True
        handles = list(adapter._home_stores.values())
        adapter._home_stores.clear()
    for handle in handles:
        if handle is not None:
            with contextlib.suppress(Exception):
                handle.close()


def _parse_api_before_cursor(raw_cursor, *, order, offset, view, error_response):
    from persistence.conversation.messages import TranscriptCursor

    if raw_cursor is None:
        return None, None
    if order == "oldest":
        return None, error_response("before_cursor is incompatible with order=oldest", 400, code="invalid_pagination")
    if offset > 0:
        return None, error_response("before_cursor is incompatible with offset", 400, code="invalid_pagination")
    try:
        parsed = TranscriptCursor.decode(raw_cursor)
    except ValueError as exc:
        return None, error_response(str(exc), 400, code="invalid_pagination")
    if parsed.view is not view:
        return None, error_response("before_cursor view does not match include_compacted", 400, code="invalid_pagination")
    return parsed, None


async def read_session_messages_response(adapter, request, *, coerce_bool, error_response, json_response):
    """Handle ``GET /api/sessions/{session_id}/messages`` including opt-in ``tool_preview_chars`` and ``before_cursor``."""
    from persistence.conversation.messages import TranscriptRead, TranscriptView

    session_id = request.match_info["session_id"]
    _, err = await adapter._get_existing_session_or_404(session_id)
    if err:
        return err
    store = adapter._store_beside(await adapter._ensure_store_async())
    resolved_id = await store.aio.lineage.resolve_resume_target(session_id)
    raw_limit, raw_offset = request.query.get("limit"), request.query.get("offset", "0")
    order = request.query.get("order")
    if order not in (None, "oldest", "latest"):
        return error_response("order must be one of: oldest, latest", 400, code="invalid_pagination")
    try:
        offset = int(raw_offset)
        requested_limit = None if raw_limit is None else int(raw_limit)
    except (TypeError, ValueError):
        offset = requested_limit = -1
    if offset < 0 or (requested_limit is not None and requested_limit < 0):
        return error_response("limit and offset must be non-negative integers", 400, code="invalid_pagination")
    raw_preview = request.query.get("tool_preview_chars")
    tool_preview_chars = None
    if raw_preview is not None and raw_preview != "":
        try:
            tool_preview_chars = int(raw_preview)
        except (TypeError, ValueError):
            tool_preview_chars = -1
        if tool_preview_chars < 1 or tool_preview_chars > 65536:
            return error_response("tool_preview_chars must be an integer between 1 and 65536", 400, code="invalid_pagination")
    include_compacted = coerce_bool(request.query.get("include_compacted"), default=False)
    view = TranscriptView.DISPLAY if include_compacted else TranscriptView.ACTIVE
    parsed_cursor, cursor_err = _parse_api_before_cursor(
        request.query.get("before_cursor"), order=order, offset=offset, view=view, error_response=error_response,
    )
    if cursor_err is not None:
        return cursor_err
    default_page = requested_limit is None and parsed_cursor is None
    latest_page = order == "latest" or parsed_cursor is not None or (order is None and default_page)
    limit = 500 if requested_limit is None else min(requested_limit, 500)
    try:
        page = await store.aio.messages.read_transcript_page(resolved_id, TranscriptRead(
            view=view, limit=limit, offset=offset, latest=latest_page,
            before_cursor=parsed_cursor, include_lineage=True,
            tool_preview_chars=tool_preview_chars))
    except ValueError as exc:
        return error_response(str(exc), 400, code="invalid_pagination")
    pagination = {
        "limit": limit, "offset": offset,
        "order": order or ("latest" if latest_page else "oldest"),
        "returned": len(page.rows),
    }
    if latest_page:
        pagination["has_more"] = page.has_more
        pagination["next_cursor"] = page.next_cursor.encode() if page.next_cursor is not None else None
    return json_response({
        "object": "list", "session_id": resolved_id,
        "data": [adapter._message_response(m.as_wire_row()) for m in page.rows],
        "pagination": pagination,
    })


async def read_session_single_message_response(adapter, request, *, error_response, json_response):
    """Handle ``GET /api/sessions/{session_id}/messages/{message_id}`` for preview expansion."""
    session_id = request.match_info["session_id"]
    try:
        message_id = int(request.match_info["message_id"])
    except (TypeError, ValueError):
        return error_response("Message not found", 404, code="message_not_found")
    if message_id < 1:
        return error_response("Message not found", 404, code="message_not_found")
    _, err = await adapter._get_existing_session_or_404(session_id)
    if err:
        return err
    store = adapter._store_beside(await adapter._ensure_store_async())
    resolved_id = await store.aio.lineage.resolve_resume_target(session_id)
    row = await store.aio.messages.read_display_message(resolved_id, message_id, include_lineage=True)
    if row is None:
        return error_response("Message not found", 404, code="message_not_found")
    return json_response({
        "object": "hermes.message",
        "session_id": resolved_id,
        "data": adapter._message_response(row.as_wire_row()),
    })


def _encode_sessions_list_payload(adapter, sessions: list[dict[str, Any]], *, limit: int, offset: int) -> tuple[bytes, str]:
    windowed = sum(1 for s in sessions if not s.get("pinned"))
    payload = {
        "object": "list",
        "data": [adapter._session_response(s) for s in sessions],
        "limit": limit,
        "offset": offset,
        "has_more": windowed >= limit,
    }
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    etag = f'"{hashlib.sha256(body).hexdigest()}"'
    return body, etag


def _conditional_api_list_response(request: web.Request, body: bytes, etag: str) -> web.Response:
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    inm = request.headers.get("If-None-Match")
    if inm:
        if inm.strip() == "*" or any(tok.strip().removeprefix("W/") == etag for tok in inm.split(",")):
            return web.Response(status=304, headers=headers)
    return web.Response(body=body, content_type="application/json", headers=headers)


async def _get_or_compute_api_sessions(
    key: tuple[Any, ...], compute: Callable[[], Any]
) -> tuple[bytes, str]:
    now = time.monotonic()
    with _api_sessions_lock:
        entry = _api_sessions_cache.get(key)
        if entry is not None:
            body, etag, ts, gen = entry
            if gen == _api_sessions_gen and (now - ts) <= _API_SESSIONS_TTL_S:
                _api_sessions_cache.move_to_end(key)
                return body, etag
            _api_sessions_cache.pop(key, None)
        start_gen = _api_sessions_gen

    loop = asyncio.get_running_loop()
    loop_map = _api_in_flight.setdefault(loop, {})
    existing = loop_map.get(key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _worker() -> tuple[bytes, str]:
        try:
            body, etag = await compute()
            with _api_sessions_lock:
                if _api_sessions_gen == start_gen:
                    _api_sessions_cache[key] = (body, etag, time.monotonic(), start_gen)
                    _api_sessions_cache.move_to_end(key)
                    while len(_api_sessions_cache) > _API_SESSIONS_CACHE_MAX:
                        _api_sessions_cache.popitem(last=False)
            return body, etag
        finally:
            if loop_map.get(key) is task:
                loop_map.pop(key, None)

    task = loop.create_task(_worker())
    loop_map[key] = task
    task.add_done_callback(lambda d: None if d.cancelled() else d.exception())
    return await asyncio.shield(task)


async def _list_title_filtered_sessions(
    adapter, store, *, limit: int, offset: int, source: Optional[str],
    include_children: bool, title_filter: str, include_hidden: bool,
    session_row, reset_title_owner, drain_gate,
) -> list[dict[str, Any]]:
    from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow

    async def _list() -> list[dict[str, Any]]:
        entries = await store.aio.sessions.list_sessions(
            SessionQuery(
                sources=(source,) if source else None,
                include_children=include_children,
                order=SessionOrder.LAST_ACTIVE,
                include_pinned=True,
                search_text=title_filter,
                include_hidden=include_hidden,
            ),
            SessionWindow(limit=limit, offset=offset),
        )
        matched = [e for e in entries if (e.session.title or "").strip() == title_filter]
        return [session_row(e.session, e) for e in matched]

    sessions = await _list() or (await reset_title_owner(store, title_filter, include_hidden, source))
    if not sessions:
        with contextlib.suppress(Exception):
            from bots.roster_probe import BOT_CHAT_TITLE

            def _resurrect() -> bool:
                stale = store.sessions.get_by_title(title_filter)
                return bool(stale and stale.archived and store.sessions.unarchive_recoverable(stale.session_id))

            if title_filter == BOT_CHAT_TITLE and await drain_gate(adapter).to_thread(_resurrect):
                invalidate_api_sessions_cache()
                sessions = await _list()
    return sessions


async def list_sessions_response(
    adapter, request: web.Request, *, coerce_bool, session_row, reset_title_owner, drain_gate, include_internal: bool,
) -> web.Response:
    """Handle ``GET /api/sessions`` with async singleflight + 2.0s revision-fenced TTL cache and ETag 304."""
    from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow

    store = adapter._store_beside(await adapter._ensure_store_async())
    if store is None:
        return adapter._session_db_unavailable()
    limit = adapter._parse_nonnegative_int(request.query.get("limit"), default=50, maximum=200)
    offset = adapter._parse_nonnegative_int(request.query.get("offset"), default=0, maximum=1_000_000)
    source = request.query.get("source") or None
    include_children = coerce_bool(request.query.get("include_children"), default=False)
    title_filter = (request.query.get("title") or "").strip() or None
    if title_filter is not None:
        include_hidden = coerce_bool(request.query.get("include_hidden"), default=False)
        sessions = await _list_title_filtered_sessions(
            adapter, store, limit=limit, offset=offset, source=source,
            include_children=include_children, title_filter=title_filter,
            include_hidden=include_hidden, session_row=session_row,
            reset_title_owner=reset_title_owner, drain_gate=drain_gate,
        )
        body, etag = _encode_sessions_list_payload(adapter, sessions, limit=limit, offset=offset)
        return _conditional_api_list_response(request, body, etag)

    db_key, state_db_revision_fp = await asyncio.to_thread(_resolve_api_store_fp, store)
    hide_runs = not (source or include_internal)
    cache_key = (db_key, state_db_revision_fp, limit, offset, source, include_children, hide_runs)

    async def _compute_unfiltered() -> tuple[bytes, str]:
        entries = await store.aio.sessions.list_sessions(
            SessionQuery(
                sources=(source,) if source else None,
                exclude_sources=("kanban", "tool") if hide_runs else (),
                exclude_oneshot_runs=hide_runs,
                include_children=include_children,
                order=SessionOrder.LAST_ACTIVE,
                include_pinned=True,
            ),
            SessionWindow(limit=limit, offset=offset),
        )
        rows = [session_row(e.session, e) for e in entries]
        return _encode_sessions_list_payload(adapter, rows, limit=limit, offset=offset)

    body, etag = await _get_or_compute_api_sessions(cache_key, _compute_unfiltered)
    return _conditional_api_list_response(request, body, etag)

