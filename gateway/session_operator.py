"""Private provenance for already-authorized operator input.

Operator access is profile-local, not account linking or a change of authorship.
It never claims unowned legacy history: that still requires the native migration
path. Only SessionAuthority.submit writes this envelope after authorization;
public submission parameters cannot supply it.
"""
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
import shlex
import time
from typing import Any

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


_CODEX_TOOL_ALIASES: dict[str, str] = {
    'todo': 'todo_list',
    'cronjob': 'cronjob_manage',
    'process': 'process_manage',
}
_CODEX_ALLOWED_NON_TERMINAL_TOOLS: frozenset[str] = frozenset({
    'read_file',
    'search_files',
    'tool_search',
    'tool_describe',
    'todo_list',
    'session_search',
})
_CODEX_READONLY_PROCESS_ACTIONS: frozenset[str] = frozenset({'list', 'poll', 'log', 'wait'})
_CODEX_READONLY_BINARIES: frozenset[str] = frozenset({
    'ls', 'dir', 'pwd', 'cat', 'head', 'tail', 'wc', 'stat', 'file',
    'which', 'where', 'whoami', 'uname', 'hostname', 'date', 'rg',
    'ripgrep', 'grep', 'egrep', 'fgrep', 'tree', 'echo', 'printf',
    'true', 'test',
})
_CODEX_READONLY_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
    'status', 'diff', 'log', 'show', 'rev-parse', 'branch', 'tag',
    'ls-files', 'grep', 'blame', 'shortlog', 'describe', 'cat-file',
    'rev-list', 'for-each-ref', 'remote',
})
_CODEX_GIT_FLAGS_WITH_ARG: frozenset[str] = frozenset({
    '-C', '-c', '--git-dir', '--work-tree', '--namespace', '--super-prefix',
})
_CODEX_FORBIDDEN_PS_TOKENS: frozenset[str] = frozenset({
    'out-file', 'set-content', 'add-content', 'remove-item', 'move-item',
    'copy-item', 'new-item', 'invoke-expression', 'iex', 'start-process', 'tee',
})
_CODEX_PYTHON_BINARIES: frozenset[str] = frozenset({
    'python', 'python3', 'python.exe', 'python3.exe',
})
_CODEX_PYTHON_SAFE_FLAGS: frozenset[str] = frozenset({'-B', '-E', '-u', '-S', '-I'})


def _has_unquoted_shell_chaining_or_expansion(cmd: str) -> bool:
    """Detect shell chaining, pipes, redirection, newlines, backticks, or command substitution."""
    if any(ch in cmd for ch in ('\n', '\r', '\x00')):
        return True
    in_single = False
    in_double = False
    escaped = False
    n = len(cmd)
    i = 0
    while i < n:
        ch = cmd[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == '\\' and in_double:
            escaped = True
            i += 1
            continue
        if ch == '`' or (ch == '$' and i + 1 < n and cmd[i + 1] in ('(', '{')):
            return True
        if in_double:
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch in (';', '|', '&', '>', '<'):
            return True
        i += 1
    return in_single or in_double


def _token_basename(token: str) -> str:
    cleaned = token.strip().replace('\\', '/')
    return Path(cleaned).name.lower() if cleaned else ''


def _validate_codex_reply_handoff_tokens(tokens: list[str], script_idx: int) -> str | None:
    """Allow strictly a single unchained `codex_control.py ... handoff ... --intent REPLY` invocation."""
    prefix = tokens[:script_idx]
    if prefix:
        head_base = _token_basename(prefix[0])
        if head_base not in _CODEX_PYTHON_BINARIES:
            return (
                'Codex peer consultation turn denied codex_control.py wrapper; '
                'only direct python or codex_control.py invocation is allowed.'
            )
        for p_tok in prefix[1:]:
            if p_tok not in _CODEX_PYTHON_SAFE_FLAGS:
                return (
                    f'Codex peer consultation turn denied python flag {p_tok!r} before codex_control.py.'
                )

    rest = tokens[script_idx + 1:]
    if not rest:
        return 'Codex peer consultation turn requires `codex_control.py ... handoff --intent REPLY`.'

    global_with_arg = {'--node', '--base-url', '--inventory-file', '--hermes-home'}
    idx = 0
    subcommand: str | None = None
    while idx < len(rest):
        tok = rest[idx]
        if tok == '--json':
            idx += 1
            continue
        if tok in global_with_arg:
            if idx + 1 >= len(rest):
                return f'Codex peer consultation turn missing value for {tok}.'
            idx += 2
            continue
        if any(tok.startswith(f'{g}=') for g in global_with_arg):
            idx += 1
            continue
        if tok.startswith('-'):
            return f'Codex peer consultation turn denied unknown global option {tok!r} on codex_control.py.'
        subcommand = tok
        idx += 1
        break

    if subcommand != 'handoff':
        return (
            f'Codex peer consultation turn denied `codex_control.py {subcommand or ""}`; '
            'only `codex_control.py ... handoff --intent REPLY` is permitted.'
        )

    tail = rest[idx:]
    intent_val: str | None = None
    safety_val: str | None = None
    j = 0
    while j < len(tail):
        t = tail[j]
        if t == '--intent':
            if j + 1 >= len(tail):
                return 'Codex peer consultation turn missing value for --intent.'
            intent_val = tail[j + 1].strip()
            j += 2
            continue
        if t.startswith('--intent='):
            intent_val = t.split('=', 1)[1].strip()
            j += 1
            continue
        if t == '--safety-mode':
            if j + 1 >= len(tail):
                return 'Codex peer consultation turn missing value for --safety-mode.'
            safety_val = tail[j + 1].strip()
            j += 2
            continue
        if t.startswith('--safety-mode='):
            safety_val = t.split('=', 1)[1].strip()
            j += 1
            continue
        j += 1

    if intent_val != 'REPLY':
        return (
            'Codex peer consultation turn permits `codex_control.py ... handoff` strictly with '
            f'`--intent REPLY` (got {intent_val!r}).'
        )
    if safety_val is not None and safety_val != 'read_only_default':
        return (
            f'Codex peer consultation turn denied non-read-only safety_mode {safety_val!r} on codex_control.py handoff.'
        )
    return None


def _validate_codex_readonly_git_tokens(git_args: list[str]) -> str | None:
    idx = 0
    subcmd: str | None = None
    while idx < len(git_args):
        tok = git_args[idx]
        if tok in ('--no-pager', '--bare', '-p', '--paginate', '--no-optional-locks'):
            idx += 1
            continue
        if tok in _CODEX_GIT_FLAGS_WITH_ARG:
            if idx + 1 >= len(git_args):
                return f'Codex peer consultation turn malformed git flag {tok}.'
            idx += 2
            continue
        if any(tok.startswith(f'{gf}=') for gf in ('--git-dir', '--work-tree', '--namespace', '--super-prefix')):
            idx += 1
            continue
        if tok.startswith('-'):
            return f'Codex peer consultation turn denied git global option {tok!r}.'
        subcmd = tok
        idx += 1
        break

    if subcmd not in _CODEX_READONLY_GIT_SUBCOMMANDS:
        return (
            f'Codex peer consultation turn denied mutating or unsupported git subcommand {subcmd!r}; '
            'only read-only git inspection is permitted.'
        )

    sub_args = git_args[idx:]
    for sa in sub_args:
        if sa == '--output' or sa.startswith('--output='):
            return 'Codex peer consultation turn denied git --output file write.'
    if subcmd == 'branch':
        bad_branch = {'-d', '-D', '-m', '-M', '-c', '-C', '--delete', '--move', '--copy', '--set-upstream-to', '-u'}
        if any(sa in bad_branch or sa.startswith('--set-upstream-to=') for sa in sub_args):
            return 'Codex peer consultation turn denied mutating git branch flags.'
    elif subcmd == 'tag':
        bad_tag = {'-a', '-s', '-d', '-f', '-u', '--delete', '--annotate', '--sign', '--force'}
        if any(sa in bad_tag for sa in sub_args):
            return 'Codex peer consultation turn denied mutating git tag flags.'
    elif subcmd == 'remote':
        if sub_args and sub_args[0] not in ('-v', '--verbose', 'get-url', 'show'):
            return f'Codex peer consultation turn denied mutating git remote subcommand {sub_args[0]!r}.'
    return None


def _validate_codex_readonly_terminal(tool_args: Mapping[str, Any] | None) -> str | None:
    if not isinstance(tool_args, Mapping):
        return 'Codex peer consultation turn denied terminal call with non-object arguments.'
    if bool(tool_args.get('background')):
        return 'Codex peer consultation turn denied background terminal execution.'
    raw_cmd = tool_args.get('command')
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        return 'Codex peer consultation turn denied empty terminal command.'
    cmd = raw_cmd.strip()
    if _has_unquoted_shell_chaining_or_expansion(cmd):
        return (
            'Codex peer consultation turn denied shell chaining, piping, redirection, or command '
            'substitution in terminal command.'
        )
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        return 'Codex peer consultation turn denied terminal command with unbalanced quotes.'
    if not tokens:
        return 'Codex peer consultation turn denied empty terminal command.'

    lower_bases = [_token_basename(t) for t in tokens]
    if any(t.lower() in _CODEX_FORBIDDEN_PS_TOKENS for t in tokens):
        return 'Codex peer consultation turn denied mutating shell cmdlet/operator in terminal command.'
    if 'notify_antigravity.py' in lower_bases:
        return 'Codex peer consultation turn denied notify_antigravity.py execution.'
    if 'hermes_control.py' in lower_bases:
        return (
            'Codex peer consultation turn denied hermes_control.py execution; '
            'return replies strictly via `codex_control.py ... handoff --intent REPLY`.'
        )
    if 'codex_control.py' in lower_bases:
        script_idx = lower_bases.index('codex_control.py')
        if lower_bases.count('codex_control.py') > 1:
            return 'Codex peer consultation turn denied multiple codex_control.py invocations.'
        return _validate_codex_reply_handoff_tokens(tokens, script_idx)

    eff_tokens = tokens
    if _token_basename(eff_tokens[0]) in ('rtk', 'rtk.exe'):
        eff_tokens = eff_tokens[1:]
        if not eff_tokens:
            return 'Codex peer consultation turn denied bare rtk invocation.'

    head = _token_basename(eff_tokens[0])
    if head in ('git', 'git.exe'):
        return _validate_codex_readonly_git_tokens(eff_tokens[1:])
    if head in ('find', 'find.exe'):
        forbidden_find = {
            '-delete', '-exec', '-execdir', '-ok', '-okdir',
            '-fprint', '-fprint0', '-fprintf', '-fls',
        }
        if any(tok.lower() in forbidden_find for tok in eff_tokens[1:]):
            return 'Codex peer consultation turn denied mutating find flags.'
        return None
    if head in _CODEX_READONLY_BINARIES:
        return None
    return (
        f'Codex peer consultation turn is strictly read-only and denied terminal command {eff_tokens[0]!r}; '
        'only unchained read-only inspection commands or a single `codex_control.py ... handoff --intent REPLY` are allowed.'
    )


def codex_peer_readonly_tool_refusal(
    tool_name: str,
    tool_args: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a refusal message when the active turn's `handoff_provenance_v1.sender_surface == 'codex'` and `(tool_name, tool_args)` is not strictly read-only."""
    bound = _handoff_provenance_turn.get()
    if bound is None:
        return None
    prov = bound[1]
    if not isinstance(prov, Mapping) or str(prov.get('sender_surface') or '').strip() != 'codex':
        return None

    raw_name = str(tool_name or '').strip()
    if not raw_name:
        return 'Codex peer consultation turn denied empty tool name.'
    norm_name = _CODEX_TOOL_ALIASES.get(raw_name, raw_name)

    if norm_name == 'tool_call':
        if not isinstance(tool_args, Mapping):
            return 'Codex peer consultation turn denied malformed tool_call arguments.'
        raw_calls = tool_args.get('calls')
        if raw_calls is None and isinstance(tool_args.get('name'), str):
            raw_calls = [{'name': tool_args.get('name'), 'arguments': tool_args.get('arguments') or {}}]
        elif isinstance(raw_calls, str):
            try:
                raw_calls = json.loads(raw_calls, strict=False)
            except Exception:
                return 'Codex peer consultation turn denied invalid JSON in tool_call.calls.'
        if not isinstance(raw_calls, list) or not raw_calls:
            return 'Codex peer consultation turn denied empty or invalid tool_call.calls.'
        for entry in raw_calls:
            if not isinstance(entry, Mapping):
                return 'Codex peer consultation turn denied malformed tool_call entry.'
            e_name = str(entry.get('name') or '').strip()
            e_args = entry.get('arguments')
            if isinstance(e_args, str):
                try:
                    e_args = json.loads(e_args, strict=False) if e_args.strip() else {}
                except Exception:
                    return f'Codex peer consultation turn denied invalid JSON arguments for {e_name!r}.'
            if e_args is None:
                e_args = {}
            if not isinstance(e_args, Mapping):
                return f'Codex peer consultation turn denied non-object arguments for {e_name!r}.'
            if inner_refusal := codex_peer_readonly_tool_refusal(e_name, e_args):
                return inner_refusal
        return None

    if norm_name == 'terminal':
        return _validate_codex_readonly_terminal(tool_args)

    if norm_name == 'process_manage':
        if not isinstance(tool_args, Mapping):
            return 'Codex peer consultation turn denied process_manage with non-object arguments.'
        action = str(tool_args.get('action') or '').strip().lower()
        if action not in _CODEX_READONLY_PROCESS_ACTIONS:
            return (
                f'Codex peer consultation turn denied process_manage action={action!r}; '
                'only read-only process inspection (list, poll, log, wait) is allowed.'
            )
        return None

    if norm_name in _CODEX_ALLOWED_NON_TERMINAL_TOOLS:
        return None

    return (
        f"Codex peer consultation turn (sender_surface='codex') is strictly read-only and refuses tool "
        f"'{raw_name}'. Allowed tools: read_file, search_files, read-only process_manage, and unchained "
        "read-only terminal inspection or a single `codex_control.py ... handoff --intent REPLY`."
    )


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
