"""Host-owned `TurnProvenance` lifecycle, compression rebinding, and detached masking (`B1`, `B2`, `H1`).

Constructs immutable, JSON-wire-safe 17-key `turn_provenance` payloads delivered exclusively via
published additive plugin hook keyword arguments (`pre_llm_call`, `pre_tool_call`, `post_tool_call`,
`pre_verify`, `pre_verify_no_edits`) across both `in_process` and `plugins.isolation: host` modes.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
import os
from pathlib import Path
from threading import RLock
from typing import Any
import weakref

from agent.delegation_context import (
    TaskIntent,
    current_task_intent,
    is_dispatcher_owned_worker_context,
    owned_kanban_task,
)

TURN_PROVENANCE_SCHEMA_VERSION = 1

PRINCIPAL_KINDS: frozenset[str] = frozenset(
    {"human", "peer_bridge", "subagent_delegate", "cron", "kanban_worker", "system"}
)
BRIDGE_INTENTS: frozenset[str] = frozenset({"REQUEST", "REPLY", "FYI", "NONE"})
SAFETY_MODES: frozenset[str] = frozenset(
    {"read_only_default", "worktree_write", "worktree_auto_iterate", "standard"}
)
EXECUTION_POSTURES: frozenset[str] = frozenset(
    {
        "terminal_or_relay",
        "read_only_review",
        "continuation_dispatch_only",
        "authorized_worktree_apply",
        "escalation_stop",
        "interactive_task",
    }
)

EXPECTED_WIRE_KEYS: tuple[str, ...] = (
    "schema_version",
    "session_id",
    "previous_session_id",
    "turn_id",
    "task_id",
    "principal_kind",
    "is_bot_author",
    "bridge_intent",
    "safety_mode",
    "execution_posture",
    "correlation_id",
    "mission_id",
    "authoritative_goal_text",
    "authorized_roots",
    "explicit_pinned_paths",
    "release_receipt_verified",
    "authority_active",
)


def _normalize_roots(raw_roots: Sequence[str] | None) -> tuple[str, ...]:
    if not raw_roots:
        return ()
    out: list[str] = []
    for item in raw_roots:
        if not isinstance(item, str) or not item.strip():
            continue
        cleaned = item.strip()
        resolved = cleaned
        with suppress(OSError, ValueError):
            p = Path(cleaned)
            if p.is_absolute():
                resolved = str(p.resolve())
        if resolved not in out:
            out.append(resolved)
    return tuple(out)


def _normalize_str_tuple(raw_items: Sequence[str] | None) -> tuple[str, ...]:
    if not raw_items:
        return ()
    out: list[str] = []
    for item in raw_items:
        if isinstance(item, str) and item.strip():
            cleaned = item.strip()
            if cleaned not in out:
                out.append(cleaned)
    return tuple(out)


def _discover_local_roots(extra_roots: Sequence[str] | None = None) -> tuple[str, ...]:
    candidates: list[str] = list(extra_roots or ())
    with suppress(Exception):
        from agent.runtime_cwd import scoped_session_cwd, scope_terminal_cwd

        scwd = scoped_session_cwd()
        if scwd:
            candidates.append(scwd)
        tcwd = scope_terminal_cwd()
        if tcwd:
            candidates.append(tcwd)
    return _normalize_roots(candidates)


@dataclass(frozen=True)
class TurnProvenance:
    """Immutable host provenance record for one logical turn."""

    schema_version: int = TURN_PROVENANCE_SCHEMA_VERSION
    session_id: str = ""
    previous_session_id: str = ""
    turn_id: str = ""
    task_id: str = ""
    principal_kind: str = "human"
    is_bot_author: bool = False
    bridge_intent: str = "NONE"
    safety_mode: str = "standard"
    execution_posture: str = "interactive_task"
    correlation_id: str = ""
    mission_id: str = ""
    authoritative_goal_text: str | None = None
    authorized_roots: tuple[str, ...] = ()
    explicit_pinned_paths: tuple[str, ...] = ()
    release_receipt_verified: bool = False
    authority_active: bool = True

    def masked(self) -> TurnProvenance:
        """Return a non-authoritative projection for detached forks / side questions / replays."""
        if not self.authority_active and not self.release_receipt_verified:
            return self
        return replace(self, authority_active=False, release_receipt_verified=False)

    def to_wire_dict(self) -> dict[str, Any]:
        """Serialize to the exact 17-key JSON-safe wire dict consumed by plugins."""
        active = bool(self.authority_active)
        goal = (
            self.authoritative_goal_text.strip()
            if isinstance(self.authoritative_goal_text, str) and self.authoritative_goal_text.strip()
            else None
        )
        return {
            "schema_version": int(self.schema_version),
            "session_id": str(self.session_id or ""),
            "previous_session_id": str(self.previous_session_id or ""),
            "turn_id": str(self.turn_id or ""),
            "task_id": str(self.task_id or ""),
            "principal_kind": str(self.principal_kind if self.principal_kind in PRINCIPAL_KINDS else "system"),
            "is_bot_author": bool(self.is_bot_author),
            "bridge_intent": str(self.bridge_intent if self.bridge_intent in BRIDGE_INTENTS else "NONE"),
            "safety_mode": str(self.safety_mode if self.safety_mode in SAFETY_MODES else "standard"),
            "execution_posture": str(
                self.execution_posture if self.execution_posture in EXECUTION_POSTURES else "interactive_task"
            ),
            "correlation_id": str(self.correlation_id or ""),
            "mission_id": str(self.mission_id or ""),
            "authoritative_goal_text": goal,
            "authorized_roots": [str(r) for r in self.authorized_roots if isinstance(r, str) and r],
            "explicit_pinned_paths": [str(p) for p in self.explicit_pinned_paths if isinstance(p, str) and p],
            "release_receipt_verified": bool(self.release_receipt_verified and active),
            "authority_active": active,
        }


class _ProvenanceScope:
    """Mutable turn lifecycle container synchronized under `_LOCK`."""

    def __init__(self, record: TurnProvenance, *, detached: bool = False) -> None:
        self.turn_id: str = record.turn_id
        self.initial_session_id: str = record.session_id
        self.record: TurnProvenance = record
        self.detached: bool = detached
        self.closed: bool = False
        self.token: Token[_ProvenanceScope | None] | None = None


_LOCK = RLock()
_MASKED: ContextVar[bool] = ContextVar("hermes_turn_provenance_masked", default=False)
_CURRENT_SCOPE: ContextVar[_ProvenanceScope | None] = ContextVar("hermes_turn_provenance_scope", default=None)
_BY_SESSION: dict[str, _ProvenanceScope] = {}
_BY_TURN: dict[str, _ProvenanceScope] = {}
_BY_AGENT_ID: dict[int, tuple[object, _ProvenanceScope]] = {}


def is_turn_provenance_masked() -> bool:
    """True when running inside a detached fork or side-question masking scope (`H1`)."""
    return bool(_MASKED.get())


@contextmanager
def masked_turn_provenance() -> Iterator[None]:
    """Fence parent `TurnProvenance` inside detached plugin forks and side questions (`H1`)."""
    token = _MASKED.set(True)
    try:
        yield
    finally:
        _MASKED.reset(token)


def derive_turn_provenance(
    *,
    session_id: str,
    turn_id: str,
    task_id: str = "",
    platform: str = "",
    parent_session_id: str = "",
    task_intent: TaskIntent | None = None,
    turn_author: Mapping[str, Any] | None = None,
    display_kind: str | None = None,
    authorized_roots: Sequence[str] | None = None,
    explicit_pinned_paths: Sequence[str] | None = None,
    release_receipt_verified: bool = False,
) -> TurnProvenance:
    """Derive host `TurnProvenance` after rotated-session recovery (`B1`, `B2`, `B3`, `B5`)."""
    masked = is_turn_provenance_masked()
    clean_sid = str(session_id or "").strip()
    clean_tid = str(turn_id or "").strip()
    clean_task = str(task_id or "").strip()
    clean_plat = str(platform or "").strip().lower()
    clean_parent = str(parent_session_id or "").strip()
    clean_disp = str(display_kind or "").strip().lower()
    author_is_bot = bool(isinstance(turn_author, Mapping) and turn_author.get("is_bot"))

    handoff: dict[str, Any] | None = None
    kanban_card: dict[str, Any] | None = None
    with suppress(Exception):
        from gateway.session_operator import admission_handoff_provenance, admission_kanban_card

        handoff = admission_handoff_provenance()
        kanban_card = admission_kanban_card()

    # 1. Server-admitted operator handoff provenance (`handoff_provenance_v1`)
    if isinstance(handoff, Mapping):
        h_roots = _normalize_roots(tuple(handoff.get("authorized_roots") or ())) or _discover_local_roots(
            authorized_roots
        )
        h_pins = _normalize_str_tuple(tuple(handoff.get("explicit_pinned_paths") or ())) or _normalize_str_tuple(
            explicit_pinned_paths
        )
        h_goal = handoff.get("authoritative_goal_text")
        h_active = bool(handoff.get("authority_active", True)) and not masked
        return TurnProvenance(
            schema_version=TURN_PROVENANCE_SCHEMA_VERSION,
            session_id=clean_sid,
            previous_session_id="",
            turn_id=clean_tid,
            task_id=clean_task,
            principal_kind="peer_bridge",
            is_bot_author=bool(handoff.get("is_bot_author", True)),
            bridge_intent=str(handoff.get("bridge_intent") or "NONE"),
            safety_mode=str(handoff.get("safety_mode") or "read_only_default"),
            execution_posture=str(handoff.get("execution_posture") or "terminal_or_relay"),
            correlation_id=str(handoff.get("correlation_id") or ""),
            mission_id=str(handoff.get("mission_id") or ""),
            authoritative_goal_text=(h_goal.strip() if isinstance(h_goal, str) and h_goal.strip() else None),
            authorized_roots=h_roots,
            explicit_pinned_paths=h_pins,
            release_receipt_verified=False,
            authority_active=h_active,
        )

    # 2. Trusted native subagent `TaskIntent`
    resolved_intent = task_intent
    if resolved_intent is None and clean_sid and clean_parent:
        resolved_intent = current_task_intent(clean_sid, clean_parent)
    if resolved_intent is not None:
        return TurnProvenance(
            schema_version=TURN_PROVENANCE_SCHEMA_VERSION,
            session_id=clean_sid,
            previous_session_id="",
            turn_id=clean_tid,
            task_id=clean_task,
            principal_kind="subagent_delegate",
            is_bot_author=author_is_bot,
            bridge_intent="NONE",
            safety_mode="standard",
            execution_posture="interactive_task",
            correlation_id="",
            mission_id="",
            authoritative_goal_text=resolved_intent.goal_text,
            authorized_roots=_discover_local_roots(authorized_roots),
            explicit_pinned_paths=_normalize_str_tuple(explicit_pinned_paths),
            release_receipt_verified=False,
            authority_active=not masked,
        )

    # 3. Kanban dispatcher worker (`owned_kanban_task()` or `kanban_card_v1`)
    kb_task = owned_kanban_task()
    is_kb_source = is_dispatcher_owned_worker_context() and (
        os.environ.get("HERMES_SESSION_SOURCE", "").strip().lower() == "kanban"
    )
    if kb_task or is_kb_source or isinstance(kanban_card, Mapping):
        kb_ws = os.environ.get("HERMES_KANBAN_WORKSPACE", "").strip() if is_dispatcher_owned_worker_context() else ""
        extra = [*(authorized_roots or ()), *([kb_ws] if kb_ws else [])]
        return TurnProvenance(
            schema_version=TURN_PROVENANCE_SCHEMA_VERSION,
            session_id=clean_sid,
            previous_session_id="",
            turn_id=clean_tid,
            task_id=clean_task or kb_task,
            principal_kind="kanban_worker",
            is_bot_author=author_is_bot,
            bridge_intent="NONE",
            safety_mode="standard",
            execution_posture="interactive_task",
            correlation_id="",
            mission_id="",
            authoritative_goal_text=None,
            authorized_roots=_discover_local_roots(extra),
            explicit_pinned_paths=_normalize_str_tuple(explicit_pinned_paths),
            release_receipt_verified=False,
            authority_active=not masked,
        )

    # 4. Scheduled cron or internal/bot system turn
    if clean_plat == "cron":
        return TurnProvenance(
            schema_version=TURN_PROVENANCE_SCHEMA_VERSION,
            session_id=clean_sid,
            previous_session_id="",
            turn_id=clean_tid,
            task_id=clean_task,
            principal_kind="cron",
            is_bot_author=author_is_bot,
            bridge_intent="NONE",
            safety_mode="standard",
            execution_posture="terminal_or_relay",
            correlation_id="",
            mission_id="",
            authoritative_goal_text=None,
            authorized_roots=_discover_local_roots(authorized_roots),
            explicit_pinned_paths=_normalize_str_tuple(explicit_pinned_paths),
            release_receipt_verified=False,
            authority_active=not masked,
        )

    if clean_disp in {"internal_notification", "system"} or author_is_bot:
        return TurnProvenance(
            schema_version=TURN_PROVENANCE_SCHEMA_VERSION,
            session_id=clean_sid,
            previous_session_id="",
            turn_id=clean_tid,
            task_id=clean_task,
            principal_kind="system",
            is_bot_author=author_is_bot,
            bridge_intent="NONE",
            safety_mode="standard",
            execution_posture="terminal_or_relay",
            correlation_id="",
            mission_id="",
            authoritative_goal_text=None,
            authorized_roots=_discover_local_roots(authorized_roots),
            explicit_pinned_paths=_normalize_str_tuple(explicit_pinned_paths),
            release_receipt_verified=False,
            authority_active=not masked,
        )

    # 5. Default authenticated human turn
    eff_active = not masked
    return TurnProvenance(
        schema_version=TURN_PROVENANCE_SCHEMA_VERSION,
        session_id=clean_sid,
        previous_session_id="",
        turn_id=clean_tid,
        task_id=clean_task,
        principal_kind="human",
        is_bot_author=False,
        bridge_intent="NONE",
        safety_mode="standard",
        execution_posture="interactive_task",
        correlation_id="",
        mission_id="",
        authoritative_goal_text=None,
        authorized_roots=_discover_local_roots(authorized_roots),
        explicit_pinned_paths=_normalize_str_tuple(explicit_pinned_paths),
        release_receipt_verified=bool(release_receipt_verified and eff_active),
        authority_active=eff_active,
    )


def enter_turn_provenance(record: TurnProvenance) -> _ProvenanceScope:
    """Activate `record` in the current context and session/turn registry (unless masked)."""
    masked = is_turn_provenance_masked()
    effective_record = record.masked() if masked else record
    scope = _ProvenanceScope(effective_record, detached=masked)
    if not masked:
        with _LOCK:
            if effective_record.session_id:
                _BY_SESSION[effective_record.session_id] = scope
            if effective_record.turn_id:
                _BY_TURN[effective_record.turn_id] = scope
    scope.token = _CURRENT_SCOPE.set(scope)
    return scope


def close_turn_provenance(scope: _ProvenanceScope | None) -> None:
    """Retire `scope` from `_BY_SESSION`, `_BY_TURN`, and reset `_CURRENT_SCOPE`."""
    if scope is None:
        return
    with _LOCK:
        scope.closed = True
        if not scope.detached:
            sid = scope.record.session_id
            if sid and _BY_SESSION.get(sid) is scope:
                del _BY_SESSION[sid]
            init_sid = scope.initial_session_id
            if init_sid and _BY_SESSION.get(init_sid) is scope:
                del _BY_SESSION[init_sid]
            if scope.turn_id and _BY_TURN.get(scope.turn_id) is scope:
                del _BY_TURN[scope.turn_id]
    if scope.token is not None:
        with suppress(ValueError):
            _CURRENT_SCOPE.reset(scope.token)
        scope.token = None


@contextmanager
def bind_turn_provenance(record: TurnProvenance) -> Iterator[TurnProvenance]:
    """Context-manager form of `enter_turn_provenance` / `close_turn_provenance`."""
    scope = enter_turn_provenance(record)
    try:
        yield scope.record
    finally:
        close_turn_provenance(scope)


def derive_and_enter_turn_provenance(
    agent: object,
    *,
    session_id: str,
    turn_id: str,
    task_id: str = "",
    platform: str = "",
    parent_session_id: str = "",
    task_intent: TaskIntent | None = None,
    turn_author: Mapping[str, Any] | None = None,
    display_kind: str | None = None,
    authorized_roots: Sequence[str] | None = None,
    explicit_pinned_paths: Sequence[str] | None = None,
    release_receipt_verified: bool = False,
) -> TurnProvenance:
    """Close any prior turn provenance on `agent`, then derive and enter fresh provenance."""
    close_turn_provenance_for_agent(agent)
    record = derive_turn_provenance(
        session_id=session_id,
        turn_id=turn_id,
        task_id=task_id,
        platform=platform,
        parent_session_id=parent_session_id,
        task_intent=task_intent,
        turn_author=turn_author,
        display_kind=display_kind,
        authorized_roots=authorized_roots,
        explicit_pinned_paths=explicit_pinned_paths,
        release_receipt_verified=release_receipt_verified,
    )
    scope = enter_turn_provenance(record)
    agent_key = id(agent)
    ref_obj: object = agent
    with suppress(TypeError):

        def _cleanup(_dead_ref: object, key: int = agent_key, bound_scope: _ProvenanceScope = scope) -> None:
            with _LOCK:
                cur_entry = _BY_AGENT_ID.get(key)
                if cur_entry is not None and cur_entry[1] is bound_scope:
                    del _BY_AGENT_ID[key]
            close_turn_provenance(bound_scope)

        ref_obj = weakref.ref(agent, _cleanup)
    with _LOCK:
        _BY_AGENT_ID[agent_key] = (ref_obj, scope)
    return scope.record


def close_turn_provenance_for_agent(agent: object) -> None:
    """Close and unbind the active turn provenance scope owned by `agent`, if any."""
    scope: _ProvenanceScope | None = None
    with _LOCK:
        entry = _BY_AGENT_ID.get(id(agent))
        if entry is not None:
            holder = entry[0]() if isinstance(entry[0], weakref.ReferenceType) else entry[0]
            if holder is None or holder is agent:
                del _BY_AGENT_ID[id(agent)]
                scope = entry[1]
    if scope is not None:
        close_turn_provenance(scope)


def clear_turn_provenance(session_id: str | None = None, turn_id: str | None = None) -> None:
    """Explicitly clear active provenance by `session_id` and/or `turn_id`."""
    if is_turn_provenance_masked():
        return
    targets: list[_ProvenanceScope] = []
    with _LOCK:
        if session_id and session_id in _BY_SESSION:
            targets.append(_BY_SESSION[session_id])
        if turn_id and turn_id in _BY_TURN:
            targets.append(_BY_TURN[turn_id])
    for scope in targets:
        close_turn_provenance(scope)


def get_active_turn_provenance(
    session_id: str | None = None,
    turn_id: str | None = None,
) -> TurnProvenance | None:
    """Resolve active `TurnProvenance` (masked when inside `masked_turn_provenance()`)."""
    masked = is_turn_provenance_masked()
    sid = str(session_id or "").strip()
    tid = str(turn_id or "").strip()

    with _LOCK:
        if masked:
            cur = _CURRENT_SCOPE.get()
            if cur is not None and not cur.closed:
                if (not sid or cur.record.session_id == sid) and (not tid or cur.turn_id == tid):
                    return cur.record.masked()
            cand = (_BY_TURN.get(tid) if tid else None) or (_BY_SESSION.get(sid) if sid else None)
            if cand is not None and not cand.closed:
                return cand.record.masked()
            return None

        if sid:
            by_session = _BY_SESSION.get(sid)
            if by_session is None or by_session.closed or by_session.detached:
                return None
            if tid and by_session.turn_id != tid:
                return None
            return by_session.record

        if tid:
            by_turn = _BY_TURN.get(tid)
            if by_turn is None or by_turn.closed or by_turn.detached:
                return None
            return by_turn.record

        cur = _CURRENT_SCOPE.get()
        if cur is not None and not cur.closed and not cur.detached:
            if not cur.record.session_id or _BY_SESSION.get(cur.record.session_id) is cur:
                return cur.record
        return None


def get_active_turn_provenance_wire(
    session_id: str | None = None,
    turn_id: str | None = None,
) -> dict[str, Any] | None:
    """Return wire-safe 17-key dict for active `TurnProvenance`, or `None` if unbound."""
    prov = get_active_turn_provenance(session_id=session_id, turn_id=turn_id)
    return prov.to_wire_dict() if prov is not None else None


def rebind_compressed_turn_provenance(old_id: str, new_id: str) -> TurnProvenance | None:
    """Atomically rebind active `TurnProvenance` across compression segment rotation (`B2`)."""
    if is_turn_provenance_masked():
        return None
    if type(old_id) is not str or type(new_id) is not str:
        return None
    old_clean = old_id.strip()
    new_clean = new_id.strip()
    if not old_clean or not new_clean or old_clean == new_clean:
        return None

    with _LOCK:
        scope = _BY_SESSION.get(old_clean)
        if scope is None or scope.closed or scope.detached:
            return None
        cur = _CURRENT_SCOPE.get()
        if cur is not scope:
            return None
        occupied = _BY_SESSION.get(new_clean)
        if occupied is not None and occupied is not scope:
            return None
        del _BY_SESSION[old_clean]
        rebound = replace(scope.record, session_id=new_clean, previous_session_id=old_clean)
        scope.record = rebound
        _BY_SESSION[new_clean] = scope
        if scope.turn_id:
            _BY_TURN[scope.turn_id] = scope
        return rebound


def update_turn_provenance_release_verified(
    session_id: str,
    turn_id: str,
    verified: bool,
) -> TurnProvenance | None:
    """Update `release_receipt_verified` on an active, unmasked human `TurnProvenance` (`B5`)."""
    if is_turn_provenance_masked():
        return None
    sid = str(session_id or "").strip()
    tid = str(turn_id or "").strip()
    if not sid or not tid:
        return None
    with _LOCK:
        scope = _BY_SESSION.get(sid)
        if scope is None or scope.closed or scope.detached or scope.turn_id != tid:
            return None
        if scope.record.principal_kind != "human" or not scope.record.authority_active:
            eff = False
        else:
            eff = bool(verified)
        updated = replace(scope.record, release_receipt_verified=eff)
        scope.record = updated
        return updated
