"""Shared Crew-contract and block-loop triage guard seam for Kanban.

Protects Crew-contract cards and ``crew`` board triage work from unauthorized
background ``auto_decompose_tick``, ``decompose_task``, and ``specify_task``
mutations while allowing human operators to un-strand non-Crew
``block_loop_detected`` cards via ``--force``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import os
from pathlib import Path
import re
from typing import Any

_CREW_ROLES = frozenset({"worker", "content", "verifier", "coordinator"})
_CREW_VERIFY_MODES = frozenset({"proof", "independent", "agent", "dual", "closeout"})
_CREW_PROVENANCE_EVENTS = frozenset({"crew_decision", "proof_confirm"})
_LOOP_ESCALATION_EVENT = "block_loop_detected"

_HEADER_LINE_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(?:#{1,6}[ \t]+)?(?:\*\*|\*|__|_|`)?[ \t]*"
    r"(Role|Verify|GOAL|Done when|proof command|Budget|Lands at|Artifact|Coordinator|Verifier)"
    r"[ \t]*(?:\*\*|\*|__|_|`)?[ \t]*:[ \t]*(?:\*\*|\*|__|_|`)?[ \t]*(.*?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def _clean_header_value(raw: str) -> str:
    val = (raw or "").strip()
    while len(val) >= 2 and (
        (val.startswith("**") and val.endswith("**"))
        or (val.startswith("__") and val.endswith("__"))
        or (val.startswith("`") and val.endswith("`"))
        or (val.startswith("*") and val.endswith("*"))
        or (val.startswith("_") and val.endswith("_"))
    ):
        if val.startswith(("**", "__")):
            val = val[2:-2].strip()
        else:
            val = val[1:-1].strip()
    return val


def board_allows_auto_decompose(
    board_meta: Mapping[str, Any] | None,
    *,
    global_enabled: bool = True,
) -> bool:
    """Return whether automatic triage decomposition is permitted on a board."""
    if isinstance(board_meta, Mapping):
        explicit = board_meta.get("auto_decompose")
        if isinstance(explicit, bool):
            return explicit
        if str(board_meta.get("slug") or "").strip().lower() == "crew":
            return False
    return bool(global_enabled)


def has_crew_contract_signature(body: str | None) -> bool:
    """Return True iff *body* carries >=2 canonical Crew headers including >=1 Crew-distinctive key."""
    if not body:
        return False
    canonical_keys: set[str] = set()
    distinctive_keys: set[str] = set()
    for match in _HEADER_LINE_RE.finditer(body):
        key = match.group(1).strip().lower()
        val = _clean_header_value(match.group(2))
        if key == "role":
            if val.lower() in _CREW_ROLES:
                canonical_keys.add("role")
                distinctive_keys.add("role")
        elif key == "verify":
            if val.lower() in _CREW_VERIFY_MODES:
                canonical_keys.add("verify")
                distinctive_keys.add("verify")
        elif key in {"proof command", "lands at"}:
            if val:
                canonical_keys.add(key)
                distinctive_keys.add(key)
        else:
            canonical_keys.add(key)
    return len(canonical_keys) >= 2 and len(distinctive_keys) >= 1


def _extract_task_body(task: Any) -> str:
    if task is None:
        return ""
    if isinstance(task, Mapping):
        return str(task.get("body") or "")
    return str(getattr(task, "body", "") or "")


def _extract_event_kinds(events: Iterable[Any] | None) -> set[str]:
    if not events:
        return set()
    kinds: set[str] = set()
    for ev in events:
        if isinstance(ev, str):
            kind = ev.strip()
        elif isinstance(ev, Mapping):
            kind = str(ev.get("kind") or "").strip()
        else:
            kind = str(getattr(ev, "kind", "") or "").strip()
        if kind:
            kinds.add(kind)
    return kinds


def is_crew_contract_or_loop_guarded(
    task: Any,
    *,
    events: Iterable[Any] | None = None,
    board_meta: Mapping[str, Any] | None = None,
    global_auto_decompose: bool = True,
    force: bool = False,
) -> tuple[bool, str]:
    """Evaluate shared Crew-contract and block-loop triage guard predicates."""
    if not board_allows_auto_decompose(board_meta, global_enabled=global_auto_decompose):
        return True, "board_auto_decompose_disabled"

    body = _extract_task_body(task)
    event_kinds = _extract_event_kinds(events)
    if has_crew_contract_signature(body) or bool(event_kinds & _CREW_PROVENANCE_EVENTS):
        return True, "crew_contract_guarded"

    if _LOOP_ESCALATION_EVENT in event_kinds and not force:
        return True, "block_loop_detected_requires_force"

    return False, ""


def resolve_active_board_metadata(board: str | None = None) -> dict[str, Any]:
    """Resolve ``board.json`` metadata for the board ``connect_closing()`` targets."""
    from hermes_cli import kanban_db as kb

    slug = kb._explicit_board_slug(board)
    pin = os.environ.get("HERMES_KANBAN_DB", "").strip()
    if pin and (slug is None or kb._explicit_board_intent_pinned()):
        pinned_path = Path(pin).expanduser()
        if pinned_path.name == "kanban.db" and pinned_path.parent.parent.name == "boards":
            try:
                slug = kb._normalize_board_slug(pinned_path.parent.name)
            except ValueError:
                slug = None
        elif slug is None:
            slug = kb.DEFAULT_BOARD
    if slug is None:
        slug = kb.get_current_board()
    return kb.read_board_metadata(slug)


def guard_triage_task_on_active_board(
    task: Any,
    *,
    board: str | None = None,
    force: bool = False,
) -> tuple[bool, str]:
    """Load task events + active board metadata and run ``is_crew_contract_or_loop_guarded``."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    task_id = task.get("id") if isinstance(task, Mapping) else getattr(task, "id", None)
    events = []
    if task_id:
        try:
            with kbc.connect_closing(board=board) as conn:
                events = kb.list_events(conn, str(task_id))
        except Exception:
            events = []
    board_meta = resolve_active_board_metadata(board)
    return is_crew_contract_or_loop_guarded(
        task,
        events=events,
        board_meta=board_meta,
        global_auto_decompose=True,
        force=force,
    )
