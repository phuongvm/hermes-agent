"""Which delegation backend Hermes uses: the public API behind a ``/delegation`` command.

``delegation.backend`` in config.yaml is the saved choice. A session routes on the backend its ``delegate_task``
schema was built from (``agent._delegation_backend``, captured only once the provider is available and its
``delegate_task`` schema extension builds cleanly, and pinned with ``tools`` to the session row), because that
schema (a backend's per-task parameters) is cached prompt: for a validly built session, a save or a config.yaml
edit changes nothing in a running chat and applies from its next session (``/new``). ``apply_now`` opts into
rebuilding the calling session's tools at its next turn instead, so routing and schema switch together there:
one prompt-cache break, the rule every slash command that changes prompt state follows (``--now``).

Two bounded self-healing exceptions keep ``delegate_task`` consistent with its effective routing backend:
1. An empty-configured backend (e.g. ``profiles: []`` or ``options: []``, byte-indistinguishable from a poisoned
   pin whose ``delegate_task`` missed its declared parameters) heals ``delegate_task`` in-place once routes are
   populated; once the parameter exists in the pinned schema, subsequent route/prose edits obey ``/new`` / ``--now``.
2. An unbuilt session created while its configured backend was unavailable (omitting ``delegation_backend`` from
   its pin) follows recovery config / plugin availability and heals once a valid backend is available.
A task carrying parameters its session's backend does not declare is still refused (``agent/subagents/routes.py``).

Session keys are the ``session_key`` a plugin command handler receives: the gateway/TUI route key, or the
session id on the classic in-process CLI. A turn resolves the same key from its session context, else from the
agent's session id.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import asdict, dataclass
from typing import Any, Mapping, Optional

from agent.delegation_registry import DEFAULT_BACKEND, _registry, backend_status, configured_backend
from agent.provider_registry import lower_key

logger = logging.getLogger(__name__)

_rebuild_requests: set[str] = set()
_lock = threading.Lock()


@dataclass(frozen=True)
class BackendInfo:
    """One selectable delegation backend: ``available`` False carries the ``reason`` it cannot run."""

    name: str
    label: str
    description: str
    available: bool
    reason: str = ""
    #: The backend's own route-entry keys settings editors may write (``DelegationProvider.route_keys``).
    route_keys: tuple[str, ...] = ()


def _route_keys(provider: Any) -> tuple[str, ...]:
    # A plugin's answer (possibly a list over the plugin host's wire); anything malformed declares nothing.
    try:
        raw = provider.route_keys
    except Exception:  # health: allow BLE001 -- a broken plugin property must not hide its backend
        return ()
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(k.strip() for k in raw if isinstance(k, str) and k.strip()))


def _info(name: str) -> BackendInfo:
    provider, reason = backend_status(name)
    if provider is None:
        return BackendInfo(name, name, "", False, reason)
    return BackendInfo(name, provider.display_name, provider.summary, not reason, reason, _route_keys(provider))


def list_backends() -> list[BackendInfo]:
    """``default`` first, then every registered backend (unavailable ones included, with their reason)."""
    names = [DEFAULT_BACKEND, *sorted({p.name for p in _registry.list_providers()} - {DEFAULT_BACKEND})]
    return [_info(name) for name in names]


def saved_backend() -> str:
    """``delegation.backend`` as config.yaml has it now: what a tool build reads."""
    from agent.subagents.config import _load_config
    return configured_backend(_load_config())


def offered_task_parameters() -> dict[str, dict[str, Any]]:
    """The per-task parameters a tool build would add to ``delegate_task`` now, from the function that adds them;
    empty when it would add none. Unlike a tool build it never sweeps for plugins: a backend no loaded
    plugin registered, ``default`` included, offers nothing."""
    from agent.subagents.config import _load_config
    from agent.subagents.routes import schema_extension
    config = _load_config()
    name = configured_backend(config)
    if _registry.get_provider(name) is None:  # the bundled default too: it declares none
        return {}
    try:
        return schema_extension(config)[0]
    except Exception:  # health: allow BLE001 -- a tool build that raises falls back to the static schema (tools/registry.py)
        logger.warning("delegation backend %s: its task parameters could not be read", name, exc_info=True)
        return {}


def _delegate_def(tools: Any) -> Any:
    return next((t for t in tools or () if isinstance(t, dict)
                 and (t.get("function") or {}).get("name") == "delegate_task"), None)


def _delegate_task_properties(tool_def: Any) -> Optional[dict[str, Any]]:
    if not isinstance(tool_def, Mapping):
        return None
    fn = tool_def.get("function")
    params = fn.get("parameters") if isinstance(fn, Mapping) else None
    props = params.get("properties") if isinstance(params, Mapping) else None
    tasks = props.get("tasks") if isinstance(props, Mapping) else None
    items = tasks.get("items") if isinstance(tasks, Mapping) else None
    item_props = items.get("properties") if isinstance(items, Mapping) else None
    return dict(item_props) if isinstance(item_props, Mapping) else None


def _delegate_def_is_inline(tool_def: Any) -> bool:
    if not isinstance(tool_def, Mapping):
        return False
    from tools.delegate_task_tool import _ONESHOT_DESCRIPTION_DELIVERY
    fn = tool_def.get("function")
    desc = fn.get("description") if isinstance(fn, Mapping) else None
    return isinstance(desc, str) and _ONESHOT_DESCRIPTION_DELIVERY in desc


def _is_bare_base_description(tool_def: Any) -> bool:
    if not isinstance(tool_def, Mapping):
        return False
    from tools.delegate_task_tool import _DESCRIPTION_TAIL
    fn = tool_def.get("function")
    desc = fn.get("description") if isinstance(fn, Mapping) else None
    return isinstance(desc, str) and desc.rstrip().endswith(_DESCRIPTION_TAIL)


def _config_version_safe() -> Any:
    try:
        from hermes_cli.config import get_config_path
        from hermes_cli.config_backend import config_version
        return config_version(get_config_path())
    except (FileNotFoundError, OSError, ImportError):
        return None


def _backend_schema_check(
    tool_def: Any, backend: str, config: Optional[Mapping[str, Any]] = None
) -> tuple[bool, bool]:
    """Return ``(usable, needs_heal)`` for ``tool_def`` against ``backend``."""
    key = lower_key(backend) if isinstance(backend, str) else ""
    if not key:
        return False, False
    provider, reason = backend_status(key)
    if reason or provider is None:
        return False, False
    from agent.subagents.config import _load_config
    from agent.subagents.routes import _probe_schema_extension
    cfg = dict(_load_config() or {}) if config is None else dict(config)
    cfg["backend"] = key
    declared, addendum, ok = _probe_schema_extension(provider, cfg)
    if not ok:
        return False, False
    if declared:
        props = _delegate_task_properties(tool_def)
        missing = props is None or bool(set(declared) - set(props))
        return (True, True) if missing else (True, False)
    if addendum:
        return (True, True) if _is_bare_base_description(tool_def) else (True, False)
    return True, False


def built_backend_for_tools(defs: Any) -> str:
    """Return the normalized configured backend iff ``delegate_task`` is present in ``defs``,
    the provider is available and non-raising, and ``defs`` carries its declared schema."""
    try:
        delegate_def = _delegate_def(defs)
        if delegate_def is None:
            return ""
        from agent.subagents.config import _load_config
        cfg = _load_config()
        backend = configured_backend(cfg)
        usable, needs_heal = _backend_schema_check(delegate_def, backend, cfg)
        return backend if (usable and not needs_heal) else ""
    except Exception:
        logger.debug("built_backend_for_tools check failed; omitting backend pin", exc_info=True)
        return ""


def adopt_built_backend(agent: Any, defs: Any, backend: str) -> None:
    """Record ``backend`` as the session's when the agent's ``delegate_task`` is the one ``defs`` carries (built
    from ``backend``, or pinned with it); a kept older definition keeps the backend it was built from."""
    current = _delegate_def(getattr(agent, "tools", None))
    if current is not None and current == _delegate_def(defs):
        agent._delegation_backend = backend
        agent._delegation_pin_check_state = None
    elif current is None and not backend:
        agent._delegation_backend = ""
        agent._delegation_pin_check_state = None


def reconcile_restored_delegation_tool(
    merged: list,
    *,
    same_code: bool,
    saved_backend_name: Any,
    fresh_delegate: Any,
    fresh_backend: Any,
    pinned_defs: Any,
    available: Optional[set[str]] = None,
) -> tuple[list, str, bool]:
    """Reconcile a restored ``delegate_task`` entry against its effective backend without mutating an agent.

    Returns ``(reconciled_tools, resolved_backend, healed)``. Fail-safe on unexpected internal errors so
    ``restore_agent_tool_prefix`` never aborts pin restoration.
    """
    safe_fresh_backend = fresh_backend if isinstance(fresh_backend, str) else ""
    explicit_saved = (
        lower_key(saved_backend_name)
        if isinstance(saved_backend_name, str) and saved_backend_name.strip()
        else ""
    )
    try:
        current_delegate = _delegate_def(merged)
        if current_delegate is None:
            return merged, "", False
        pinned_delegate = _delegate_def(pinned_defs)
        if not same_code or current_delegate != pinned_delegate:
            return merged, safe_fresh_backend, False

        target = explicit_saved or saved_backend()
        _, needs_heal = _backend_schema_check(current_delegate, target)
        if not needs_heal:
            resolved = explicit_saved if explicit_saved else safe_fresh_backend
            return merged, resolved, False

        pinned_inline = _delegate_def_is_inline(current_delegate)
        if (
            fresh_delegate is not None
            and lower_key(safe_fresh_backend) == target
            and _delegate_def_is_inline(fresh_delegate) == pinned_inline
        ):
            healed_delegate = fresh_delegate
        else:
            from tools.delegate_task_tool import build_delegate_task_definition

            avail_names = (
                set(available)
                if available is not None
                else {
                    (t.get("function") or {}).get("name", "")
                    for t in merged
                    if isinstance(t, dict) and (t.get("function") or {}).get("name")
                }
            )
            healed_delegate = build_delegate_task_definition(
                backend=target, available=avail_names, inline=pinned_inline
            )

        if _backend_schema_check(healed_delegate, target) != (True, False):
            return merged, explicit_saved, False

        reconciled = list(merged)
        for idx, item in enumerate(reconciled):
            if isinstance(item, dict) and (item.get("function") or {}).get("name") == "delegate_task":
                reconciled[idx] = healed_delegate
                return reconciled, target, True
        return merged, explicit_saved, False
    except Exception:
        logger.warning(
            "reconcile_restored_delegation_tool failed; keeping restored delegate_task untouched",
            exc_info=True,
        )
        fallback_backend = safe_fresh_backend if not same_code else (explicit_saved or safe_fresh_backend)
        return merged, fallback_backend, False


def pinned_backend(agent: Any) -> str:
    """The backend ``agent``'s ``delegate_task`` was built from; ``""`` for no agent (or one never built), whose
    tasks route on config.yaml's."""
    pinned = getattr(agent, "_delegation_backend", None)
    return pinned if isinstance(pinned, str) else ""


def set_global_backend(name: str, *, session_key: str = "", apply_now: bool = False) -> None:
    """Persist ``delegation.backend`` to the active profile's config.yaml (raw user config, never merged
    defaults). Running sessions keep routing on the backend their tools were built from; ``apply_now`` rebuilds
    ``session_key``'s tools at that session's next turn, so it routes on and offers the new backend's parameters
    from there (an opt-in prompt-cache break); otherwise sessions pick the switch up from ``/new``. Raises ``PermissionError`` on a package-manager-managed
    install (its config.yaml is not ours to write) and ``ValueError`` (with the reason) for a backend that cannot
    run or an ``apply_now`` without a session, before anything is written."""
    from hermes_cli.config import (
        atomic_config_write, format_managed_message, get_config_path, is_managed, user_config_edit,
    )
    if is_managed():
        raise PermissionError(format_managed_message("set delegation.backend"))
    if apply_now and not session_key:
        raise ValueError("No session to apply the switch to: apply_now needs the command's session_key.")
    key = lower_key(name)
    info = _info(key)
    if not info.available:
        raise ValueError(info.reason)
    path = get_config_path()
    with user_config_edit(path) as user_config:
        section = user_config.get("delegation")
        if not isinstance(section, dict):
            section = user_config["delegation"] = {}
        section["backend"] = key
        atomic_config_write(path, user_config)
    if apply_now:
        with _lock:
            _rebuild_requests.add(session_key)


def _current_session_key(agent: Any) -> str:
    from gateway.session_context import get_session_env
    return get_session_env("HERMES_SESSION_KEY", "") or str(getattr(agent, "session_id", "") or "")


def _heal_agent_delegation_tool(agent: Any) -> bool:
    """Self-heal an incomplete ``delegate_task`` definition in-place for a warm resident session."""
    try:
        from agent import delegation_registry
        from agent.tool_snapshot import _agent_tools_lock, persist_agent_tool_names
        from hermes_cli.observability.shared_metrics_efficiency import record_cache_break
        from tools.delegate_task_tool import adopt_session_delegation_mode, build_delegate_task_definition

        current_defs = list(getattr(agent, "tools", None) or [])
        current_delegate = _delegate_def(current_defs)
        if current_delegate is None:
            return False

        target_hint = pinned_backend(agent)
        reg_gen = delegation_registry.registry_generation()
        cfg_ver = _config_version_safe()
        cached = getattr(agent, "_delegation_pin_check_state", None)
        if (
            isinstance(cached, tuple)
            and len(cached) == 4
            and (cached[0], cached[1], cached[3]) == (reg_gen, cfg_ver, target_hint)
            and cached[2] is current_delegate
        ):
            return False

        target = target_hint or saved_backend()
        usable, needs_heal = _backend_schema_check(current_delegate, target)
        if not needs_heal:
            if usable:
                agent._delegation_pin_check_state = (reg_gen, cfg_ver, current_delegate, target_hint)
            return False

        current_names = {
            (t.get("function") or {}).get("name", "")
            for t in current_defs
            if isinstance(t, dict) and (t.get("function") or {}).get("name")
        }
        healed_delegate = build_delegate_task_definition(
            backend=target,
            available=current_names,
            inline=_delegate_def_is_inline(current_delegate),
        )
        if _backend_schema_check(healed_delegate, target) != (True, False):
            return False

        with _agent_tools_lock:
            live_defs = list(getattr(agent, "tools", None) or [])
            live_idx, live_delegate = next(
                (
                    (i, t)
                    for i, t in enumerate(live_defs)
                    if isinstance(t, dict) and (t.get("function") or {}).get("name") == "delegate_task"
                ),
                (None, None),
            )
            if live_idx is None or live_delegate != current_delegate:
                return False
            live_defs[live_idx] = healed_delegate
            agent.tools = live_defs
            agent._delegation_backend = target
            agent._delegation_pin_check_state = None
            agent._tool_snapshot_owner = object()

        adopt_session_delegation_mode(agent)
        persist_agent_tool_names(agent)
        logger.info(
            "Healed incomplete delegate_task tool for resident session %s (backend=%s); one-time prompt-cache break.",
            getattr(agent, "session_id", ""),
            target,
        )
        record_cache_break(agent, "toolset_change")
        return True
    except Exception:
        logger.warning(
            "Warm-turn delegate_task self-heal check failed for session %s; keeping live tools untouched",
            getattr(agent, "session_id", ""),
            exc_info=True,
        )
        return False


def apply_requested_tool_rebuild(agent: Any) -> bool:
    """Turn start, after the session's tools are restored: rebuild ``agent.tools`` (and with it the backend the
    session routes on) if ``set_global_backend(apply_now=True)`` asked for this session, or self-heal an
    incomplete ``delegate_task`` tool in-place for a warm resident session, and pin both to the session row so a
    later fresh agent restores them. True when the tool list changed. Forks (background review, ``/btw``) and
    subagents share the session's key but never take its request."""
    if getattr(agent, "_turn_origin", None) or getattr(agent, "_delegate_depth", 0):
        return False
    key = _current_session_key(agent)
    with _lock:
        requested = key in _rebuild_requests
        if requested:
            _rebuild_requests.discard(key)
    if not requested:
        return _heal_agent_delegation_tool(agent)
    from hermes_cli.observability.shared_metrics_efficiency import record_cache_break
    from agent.tool_snapshot import refresh_agent_mcp_tools
    before = getattr(agent, "tools", None)
    refresh_agent_mcp_tools(agent, quiet_mode=True, content_aware=True)  # adopts the saved backend, re-pins a change
    agent._delegation_pin_check_state = None
    if agent.tools is before:
        return False
    record_cache_break(agent, "toolset_change")
    return True


class DelegationBackends:
    """``ctx.delegation_backends``: this API for plugins, as plain data. It is a host remote facade, so a plugin
    running under ``plugins.isolation: host`` lists and switches the owner process's backend and sessions, not
    copies in its own process."""

    def list_backends(self) -> list[dict[str, Any]]:
        return [asdict(info) for info in list_backends()]

    def set_global_backend(self, name: str, *, session_key: str = "", apply_now: bool = False) -> None:
        set_global_backend(name, session_key=session_key, apply_now=apply_now)
