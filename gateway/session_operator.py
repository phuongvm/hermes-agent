"""Private provenance for already-authorized operator input.

Operator access is profile-local, not account linking or a change of authorship.
It never claims unowned legacy history: that still requires the native migration
path. Only SessionAuthority.submit writes this envelope after authorization;
public submission parameters cannot supply it.
"""
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
import time
from typing import Any

from gateway.codex_readonly_guard import codex_peer_readonly_tool_refusal
from gateway.owner_identity import same_owner
from persistence.core.errors import AuthorityRefusal

# Fields ``SessionAuthority.submit`` commits for a local session's input; producers commit their own envelope.
LOCAL_INPUT_FIELDS = frozenset({'text', 'attachments_v1', 'finite', 'unattended', 'hermes_launched', 'surface_v1', 'display_v1',
                                'cli_turn_v1', 'kanban_card_v1', 'handoff_provenance_v1'})

_ALLOWED_BRIDGE_INTENTS = frozenset({'REQUEST', 'REPLY', 'FYI'})
_ALLOWED_DELIVERY_MODES = frozenset({'agent_turn', 'human_relay'})
_ALLOWED_SAFETY_MODES = frozenset({'read_only_default', 'worktree_write', 'worktree_auto_iterate', 'standard'})
_ALLOWED_SENDER_SURFACES = frozenset({'antigravity', 'hermes', 'codex'})
_ALLOWED_EXECUTION_POSTURES = frozenset({
    'terminal_or_relay',
    'read_only_review',
    'continuation_dispatch_only',
    'authorized_worktree_apply',
    'escalation_stop',
    'interactive_task',
})
_HANDOFF_PROVENANCE_REQUIRED = frozenset({
    'schema_version',
    'principal_kind',
    'is_bot_author',
    'bridge_intent',
    'safety_mode',
    'execution_posture',
    'correlation_id',
    'mission_id',
    'authoritative_goal_text',
    'authorized_roots',
    'explicit_pinned_paths',
    'authority_active',
})
_HANDOFF_PROVENANCE_OPTIONAL = frozenset({'delivery_mode', 'expires_at', 'sender_surface'})
_handoff_provenance_turn: ContextVar[tuple[str, dict[str, Any]] | None] = ContextVar(
    'handoff_provenance_turn', default=None
)
_kanban_card_turn: ContextVar[tuple[str, dict[str, Any]] | None] = ContextVar(
    'kanban_card_turn', default=None
)


def _validate_str_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise AuthorityRefusal('invalid_params')
    return [item.strip() for item in value]


def admit_handoff_provenance(raw: Any) -> dict[str, Any]:
    """Validate and copy server-owned ``_handoff_provenance`` into ``handoff_provenance_v1``."""
    if not isinstance(raw, Mapping):
        raise AuthorityRefusal('invalid_params')
    keys = set(raw)
    if not _HANDOFF_PROVENANCE_REQUIRED <= keys <= (_HANDOFF_PROVENANCE_REQUIRED | _HANDOFF_PROVENANCE_OPTIONAL):
        raise AuthorityRefusal('invalid_params')
    if type(raw['schema_version']) is not int or raw['schema_version'] != 1:
        raise AuthorityRefusal('invalid_params')
    if raw['principal_kind'] != 'peer_bridge':
        raise AuthorityRefusal('invalid_params')
    if type(raw['is_bot_author']) is not bool or type(raw['authority_active']) is not bool:
        raise AuthorityRefusal('invalid_params')
    if raw['bridge_intent'] not in _ALLOWED_BRIDGE_INTENTS:
        raise AuthorityRefusal('invalid_params')
    if raw['safety_mode'] not in _ALLOWED_SAFETY_MODES:
        raise AuthorityRefusal('invalid_params')
    if raw['execution_posture'] not in _ALLOWED_EXECUTION_POSTURES:
        raise AuthorityRefusal('invalid_params')
    correlation_id = raw['correlation_id']
    mission_id = raw['mission_id']
    if not isinstance(correlation_id, str) or not correlation_id.strip() or not isinstance(mission_id, str):
        raise AuthorityRefusal('invalid_params')
    goal_text = raw['authoritative_goal_text']
    if goal_text is not None and (not isinstance(goal_text, str) or not goal_text.strip()):
        raise AuthorityRefusal('invalid_params')
    committed: dict[str, Any] = {
        'schema_version': 1,
        'principal_kind': 'peer_bridge',
        'is_bot_author': raw['is_bot_author'],
        'bridge_intent': raw['bridge_intent'],
        'safety_mode': raw['safety_mode'],
        'execution_posture': raw['execution_posture'],
        'correlation_id': correlation_id.strip(),
        'mission_id': mission_id.strip(),
        'authoritative_goal_text': goal_text.strip() if isinstance(goal_text, str) else None,
        'authorized_roots': _validate_str_list(raw['authorized_roots']),
        'explicit_pinned_paths': _validate_str_list(raw['explicit_pinned_paths']),
        'authority_active': raw['authority_active'],
    }
    if 'delivery_mode' in raw and raw['delivery_mode'] is not None:
        if raw['delivery_mode'] not in _ALLOWED_DELIVERY_MODES:
            raise AuthorityRefusal('invalid_params')
        committed['delivery_mode'] = raw['delivery_mode']
    if 'expires_at' in raw and raw['expires_at'] is not None:
        exp = raw['expires_at']
        if type(exp) is bool or not isinstance(exp, (int, float)) or float(exp) <= 0.0:
            raise AuthorityRefusal('invalid_params')
        committed['expires_at'] = float(exp)
    if 'sender_surface' in raw and raw['sender_surface'] is not None:
        surf = raw['sender_surface']
        if not isinstance(surf, str) or surf.strip() not in _ALLOWED_SENDER_SURFACES:
            raise AuthorityRefusal('invalid_params')
        committed['sender_surface'] = surf.strip()
    return committed


def restore_handoff_provenance(committed: Any) -> dict[str, Any]:
    """Re-validate a persisted or cross-process ``handoff_provenance_v1`` record."""
    return admit_handoff_provenance(committed)


def project_admitted_handoff_provenance(
    row: Mapping[str, Any] | None, *, now: float | None = None, is_replay: bool = False
) -> dict[str, Any] | None:
    """Project an admitted row's ``handoff_provenance_v1`` while fencing replay/expired authority."""
    if not isinstance(row, Mapping):
        return None
    payload = row.get('payload')
    if not isinstance(payload, Mapping) or 'handoff_provenance_v1' not in payload:
        return None
    committed = restore_handoff_provenance(payload['handoff_provenance_v1'])
    current_now = time.time() if now is None else float(now)
    expires_at = committed.get('expires_at')
    expired = isinstance(expires_at, (int, float)) and current_now > float(expires_at)
    status = str(row.get('status') or '')
    inactive = (
        is_replay
        or status in ('terminal', 'unknown')
        or row.get('outcome') is not None
        or expired
        or not committed['authority_active']
    )
    projected = dict(committed)
    projected['authority_active'] = not inactive
    return projected


@contextmanager
def handoff_provenance_turn_scope(
    admission_id: str,
    committed: Mapping[str, Any] | None,
    *,
    status: str | None = None,
    outcome: str | None = None,
    is_replay: bool = False,
):
    """Bind validated ``handoff_provenance_v1`` exclusively for the executing admission."""
    bound_val: tuple[str, dict[str, Any]] | None = None
    if committed is not None:
        projected = project_admitted_handoff_provenance(
            {'status': status or 'started', 'outcome': outcome, 'payload': {'handoff_provenance_v1': committed}},
            is_replay=is_replay,
        )
        if projected is not None:
            bound_val = (str(admission_id), projected)
    token = _handoff_provenance_turn.set(bound_val)
    try:
        yield
    finally:
        _handoff_provenance_turn.reset(token)


def admission_handoff_provenance(message_id: str | None = None) -> dict[str, Any] | None:
    """Return a copy of the active admission's ``handoff_provenance_v1`` (or ``None``)."""
    bound = _handoff_provenance_turn.get()
    if bound is None:
        return None
    if message_id is not None and str(message_id) != bound[0]:
        return None
    prov = dict(bound[1])
    prov['authorized_roots'] = list(prov['authorized_roots'])
    prov['explicit_pinned_paths'] = list(prov['explicit_pinned_paths'])
    return prov


@contextmanager
def kanban_card_turn_scope(admission_id: str, card: Mapping[str, Any] | None):
    """Bind validated ``kanban_card_v1`` exclusively for the executing admission."""
    bound_val = (str(admission_id), dict(card)) if isinstance(card, Mapping) else None
    token = _kanban_card_turn.set(bound_val)
    try:
        yield
    finally:
        _kanban_card_turn.reset(token)


def admission_kanban_card(message_id: str | None = None) -> dict[str, Any] | None:
    """Return a copy of the active admission's ``kanban_card_v1`` (or ``None``)."""
    bound = _kanban_card_turn.get()
    if bound is None:
        return None
    if message_id is not None and str(message_id) != bound[0]:
        return None
    return dict(bound[1])


def is_viewer_input(row):
    """A row a session viewer submitted through ``session.submit`` (a client's own prompt), not a producer
    admission: ``local_automation_v1`` (plugin injection, delegation completions, process and watch notices,
    /loop, heartbeat), a hosted-room task (``hosted:`` request id) or any other envelope."""
    return (not str(row['request_id']).startswith('hosted:')
            and {'text'} <= set(row['payload']) <= LOCAL_INPUT_FIELDS | {'local_operator_v1'})


def check_local_input(authority, ref, row, *, source=None):
    payload = row['payload']
    allowed = set(LOCAL_INPUT_FIELDS)
    if 'local_operator_v1' in payload:
        allowed.add('local_operator_v1')
        if payload['local_operator_v1'] != {
                'profile_id': authority.profile_id, 'session_id': ref.session_id,
                'principal_id': row['principal_id']}:
            raise AuthorityRefusal('permission_denied')
    else:
        source = source or authority.sessions[ref.session_id].source
        if not same_owner(source.user_id, row['principal_id']):  # the rule submit() stamped by
            raise AuthorityRefusal('permission_denied')
    if not {'text'} <= set(payload) <= allowed:
        raise AuthorityRefusal('permission_denied')
    if 'handoff_provenance_v1' in payload:
        restore_handoff_provenance(payload['handoff_provenance_v1'])
