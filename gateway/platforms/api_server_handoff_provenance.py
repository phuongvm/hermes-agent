"""Host-computed execution posture and server-owned handoff provenance builder (`B1`, `B3`).

Derives `execution_posture` strictly from local `MissionSnapshot`, correlation ownership,
effective `safety_mode`, phase state, and round ceilings while ensuring unbound peer
`commander_objective` strings never become `authoritative_goal_text`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from gateway.session_operator import codex_peer_readonly_tool_refusal

WORKTREE_WRITE_SAFETY_MODES: frozenset[str] = frozenset({"worktree_write", "worktree_auto_iterate"})


def compute_handoff_execution_posture(
    env: Any,
    *,
    mission_snapshot: Any = None,
    correlation_owned: bool = False,
    validate_delivery_mode_fn: Callable[[Any, str | None], str] | None = None,
) -> str:
    """Compute authoritative host `execution_posture` (`B3`) without parsing peer prose as imperatives."""
    if validate_delivery_mode_fn is not None:
        delivery_mode = validate_delivery_mode_fn(env.delivery_mode, env.intent)
    else:
        delivery_mode = str(env.delivery_mode or "agent_turn").strip()
    if delivery_mode == "human_relay" or env.intent == "FYI":
        return "terminal_or_relay"
    if env.intent == "REQUEST":
        return "read_only_review"

    from hermes_cli import bridge_mission as bm

    if mission_snapshot is not None:
        return bm.classify_mission_reply_posture(
            mission_snapshot,
            safety_mode=env.safety_mode,
            workflow_round=env.workflow_round,
            max_rounds=env.max_rounds,
        )

    verdict = bm.parse_formal_verdict(env.body)
    outcome = bm.parse_task_outcome(env.body)
    if verdict == "REJECTED: SCOPE_DRIFT":
        return "escalation_stop"
    if not correlation_owned or env.safety_mode not in WORKTREE_WRITE_SAFETY_MODES:
        return "terminal_or_relay"
    if verdict in {"APPROVED", "NOT_REQUESTED", "NOT_ELIGIBLE"} or (
        outcome == "COMPLETE" and verdict not in {"CHANGES_REQUESTED", "REJECTED"}
    ):
        return "terminal_or_relay"
    if env.workflow_round >= env.max_rounds:
        return "escalation_stop"
    if verdict in {"CHANGES_REQUESTED", "REJECTED"} or outcome in {"PARTIAL", "BLOCKED"}:
        return "authorized_worktree_apply"
    return "terminal_or_relay"


def resolve_session_authorized_roots(authority: Any, owner_id: str) -> list[str]:
    """Resolve canonical local workspace/worktree roots bound to `owner_id` (never from peer text)."""
    raw_candidates: list[str] = []
    live = (getattr(authority, "sessions", None) or {}).get(owner_id)
    runner = getattr(authority, "runner", None)
    if live is not None and getattr(live, "source", None) is not None and runner is not None:
        with suppress(Exception):
            from gateway.session_policy import policy_for_source

            policy = policy_for_source(runner, live.source)
            if policy is not None and getattr(policy, "cwd", None):
                raw_candidates.append(str(policy.cwd))

    store = getattr(authority, "persistence", None)
    bound_fn = getattr(store, "_bound_store", None) if store is not None else None
    holder = bound_fn().holder() if callable(bound_fn) else None
    if holder is not None:
        with suppress(Exception):
            from persistence.sqlite.conversation._store.local import POLICY_PREFIX

            with holder._read_ctx() as conn:
                pol_row = conn.execute(
                    "SELECT value FROM state_meta WHERE key=?", (POLICY_PREFIX + owner_id,)
                ).fetchone()
                if pol_row is not None:
                    parsed = json.loads(pol_row[0])
                    pol_cwd = (parsed.get("policy") or {}).get("cwd") if isinstance(parsed, Mapping) else None
                    if isinstance(pol_cwd, str) and pol_cwd.strip():
                        raw_candidates.append(pol_cwd.strip())
                sess_row = conn.execute("SELECT cwd FROM sessions WHERE id=?", (owner_id,)).fetchone()
                if sess_row is not None and isinstance(sess_row["cwd"], str) and sess_row["cwd"].strip():
                    raw_candidates.append(sess_row["cwd"].strip())

    roots: list[str] = []
    for raw_path in raw_candidates:
        with suppress(OSError, ValueError):
            p = Path(raw_path)
            if p.is_absolute() and p.exists():
                resolved = str(p.resolve())
                if resolved not in roots:
                    roots.append(resolved)
    return roots


def build_handoff_provenance(
    authority: Any,
    *,
    owner_id: str,
    env: Any,
    normalized_author: Mapping[str, Any],
    mission_snapshot: Any = None,
    correlation_owned: bool = False,
    secrets: Iterable[str] = (),
    scrub_fn: Callable[[str, Iterable[str]], str] | None = None,
    validate_delivery_mode_fn: Callable[[Any, str | None], str] | None = None,
) -> dict[str, Any]:
    """Construct server-owned `handoff_provenance_v1` dict (`B1`, `B3`), isolating unbound peer objectives."""
    delivery_mode = (
        validate_delivery_mode_fn(env.delivery_mode, env.intent)
        if validate_delivery_mode_fn is not None
        else str(env.delivery_mode or "agent_turn").strip()
    )
    posture = compute_handoff_execution_posture(
        env,
        mission_snapshot=mission_snapshot,
        correlation_owned=correlation_owned,
        validate_delivery_mode_fn=validate_delivery_mode_fn,
    )
    scrub = scrub_fn if scrub_fn is not None else (lambda text, _s: text)
    anchored_goal: str | None = None
    mission_id = ""
    if mission_snapshot is not None:
        mission_id = str(getattr(mission_snapshot, "mission_id", "") or "").strip()
        raw_proj = str(getattr(mission_snapshot, "objective_projection", "") or "").strip()
        if raw_proj:
            anchored_goal = scrub(raw_proj, secrets)
    prov: dict[str, Any] = {
        "schema_version": 1,
        "principal_kind": "peer_bridge",
        "is_bot_author": bool(normalized_author.get("is_bot", True)),
        "bridge_intent": env.intent,
        "delivery_mode": delivery_mode,
        "safety_mode": env.safety_mode,
        "execution_posture": posture,
        "correlation_id": scrub(env.correlation_id, secrets),
        "mission_id": mission_id,
        "authoritative_goal_text": anchored_goal,
        "authorized_roots": resolve_session_authorized_roots(authority, owner_id),
        "explicit_pinned_paths": [],
        "authority_active": True,
    }
    raw_sender_surface = str(getattr(getattr(env, "sender", None), "surface", "") or "").strip()
    if raw_sender_surface:
        prov["sender_surface"] = raw_sender_surface
    return prov
