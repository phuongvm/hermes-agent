"""Regression suite for delegation tool-pin integrity (prevention, self-healing, memo invalidation).

Windows-safe and hermetic: uses ``shutil.copytree`` (no filesystem links) and requires no ``dotenv``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping

import hermes_yaml as yaml
import pytest

from agent import delegation_backends, delegation_registry, tool_snapshot
from agent.delegation_provider import DelegationProvider
from agent.subagents import routes as delegation_routes
from hermes_cli import plugins as plugins_mod
from hermes_cli.config import atomic_config_write, get_config_path
from hermes_cli.plugins import PluginManager
from tools import delegate_task_tool, schemas as tool_schemas
from tools.registry import invalidate_check_fn_cache, registry

REPO_PLUGINS = Path(__file__).resolve().parents[2] / "plugins"


class ProfileRoutesProbeProvider(DelegationProvider):
    """Mirrors ``profile_routes`` (per-task ``profile`` enum from ``backends.profile_routes.profiles``)."""

    def __init__(self, *, available: bool = True, counter: dict[str, int] | None = None) -> None:
        self._available = available
        self.counter = counter if counter is not None else {"is_available": 0, "task_parameters": 0, "description": 0}

    @property
    def name(self) -> str:
        return "profile_routes"

    def is_available(self) -> bool:
        self.counter["is_available"] += 1
        return self._available

    def task_parameters(self, config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        self.counter["task_parameters"] += 1
        profiles = self.settings(config).get("profiles") or []
        if not profiles:
            return {}
        names = [p["name"] for p in profiles if isinstance(p, Mapping) and p.get("name")]
        if not names:
            return {}
        lines = [
            "Run this subagent as one of these Hermes profiles.",
            *(f"{p['name']}: {p.get('description', '')}".strip(": ") for p in profiles if p.get("name")),
        ]
        return {"profile": {"type": "string", "enum": names, "description": "\n".join(lines)}}

    def description(self, config: Mapping[str, Any]) -> str:
        self.counter["description"] += 1
        profiles = self.settings(config).get("profiles") or []
        if not any(isinstance(p, Mapping) and p.get("name") for p in profiles):
            return ""
        return "Each task may set `profile` to run that subagent as one of the listed Hermes profiles."

    def route_task(self, task: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        chosen = task.get("profile") or self.settings(config).get("default")
        if chosen:
            return {"model": f"profile-{chosen}-model", "label": str(chosen)}
        return {}


class ModelMapProbeProvider(DelegationProvider):
    """Mirrors ``model_map`` (per-task ``option`` enum from ``backends.model_map.options``)."""

    def __init__(self, *, available: bool = True) -> None:
        self._available = available

    @property
    def name(self) -> str:
        return "model_map"

    def is_available(self) -> bool:
        return self._available

    def task_parameters(self, config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        options = self.settings(config).get("options") or []
        if not options:
            return {}
        names = [o["name"] for o in options if isinstance(o, Mapping) and o.get("name")]
        if not names:
            return {}
        desc = "; ".join(f"{o['name']}: {o.get('description', '')}" for o in options if o.get("name"))
        return {"option": {"type": "string", "enum": names, "description": desc}}

    def description(self, config: Mapping[str, Any]) -> str:
        options = self.settings(config).get("options") or []
        if not any(isinstance(o, Mapping) and o.get("name") for o in options):
            return ""
        return "Each task may set `option` to run that subagent on one of the listed models."

    def route_task(self, task: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        chosen = task.get("option") or self.settings(config).get("default")
        for opt in self.settings(config).get("options") or []:
            if opt.get("name") == chosen:
                return {"model": opt.get("model", "mapped-model"), "label": chosen}
        return {}


class DescriptionOnlyProbeProvider(DelegationProvider):
    """Declares no per-task parameters, only a non-empty description addendum."""

    def __init__(self, prose: str = "Delegate independent subtasks cleanly.") -> None:
        self.prose = prose

    @property
    def name(self) -> str:
        return "prose_only"

    def task_parameters(self, config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        return {}

    def description(self, config: Mapping[str, Any]) -> str:
        return self.prose

    def route_task(self, task: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        return {"model": "prose-model"}


class _PinStore:
    """In-memory session pin recorder matching ``db.update_session_tool_names`` JSON round-trip."""

    def __init__(self) -> None:
        self.pins: dict[str, dict[str, Any]] = {}
        self.writes: int = 0

    def update_session_tool_names(self, session_id: str, pin: dict[str, Any]) -> None:
        self.writes += 1
        self.pins[session_id] = json.loads(json.dumps(pin))


@contextmanager
def _registered_provider(provider: DelegationProvider):
    reg = delegation_registry._registry
    prev = reg.snapshot_registration(provider.name)
    reg.register(provider)
    try:
        yield provider
    finally:
        reg.restore_registration(provider.name, provider, prev)


def _write_config(home: Path, delegation: dict[str, Any], *, disabled_plugins: tuple[str, ...] = ()) -> None:
    cfg: dict[str, Any] = {
        "tools": {"tool_search": {"enabled": "off"}},
        "plugins": {"enabled": [], "disabled": list(disabled_plugins)},
        "delegation": delegation,
    }
    atomic_config_write(home / "config.yaml", cfg)


@contextmanager
def _isolated_delegation_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delegation: dict[str, Any],
    *,
    disabled_plugins: tuple[str, ...] = (),
):
    home = tmp_path / ".hermes"
    home.mkdir(parents=True, exist_ok=True)
    bundled = tmp_path / "bundled"
    if not (bundled / "delegation").exists():
        shutil.copytree(REPO_PLUGINS / "delegation", bundled / "delegation")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(plugins_mod, "get_bundled_plugins_dir", lambda: bundled)
    monkeypatch.setattr(delegation_registry, "_first_use", {})
    _write_config(home, delegation, disabled_plugins=disabled_plugins)
    manager = PluginManager()
    monkeypatch.setattr(plugins_mod, "_plugin_manager", manager)
    manager.discover_and_load(force=True)
    invalidate_check_fn_cache()
    tool_schemas._clear_tool_defs_cache()
    try:
        yield home, manager
    finally:
        manager.unload()
        invalidate_check_fn_cache()
        tool_schemas._clear_tool_defs_cache()


def _build_agent(
    *,
    session_id: str = "sess-1",
    store: _PinStore | None = None,
    enabled_toolsets: list[str] | None = None,
    disabled_toolsets: list[str] | None = None,
    oneshot: bool = False,
):
    from run_agent import AIAgent

    if enabled_toolsets is None and disabled_toolsets is None:
        enabled_toolsets = ["delegation", "terminal"]
    agent = AIAgent(
        model="test-model",
        provider="openai",
        api_key="unused-test-key",
        base_url="http://127.0.0.1:9/v1",
        enabled_toolsets=enabled_toolsets,
        disabled_toolsets=disabled_toolsets,
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        save_trajectories=False,
    )
    if oneshot:
        from agent.oneshot_footprint import oneshot_tool_schemas

        agent.tools = oneshot_tool_schemas(agent.tools)
        delegate_task_tool.adopt_session_delegation_mode(agent)
    agent.session_id = session_id
    if store is not None:
        agent._session_db = store
    return agent


def _delegate_entry(tools: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
    for idx, td in enumerate(tools):
        if isinstance(td, dict) and (td.get("function") or {}).get("name") == "delegate_task":
            return idx, td
    raise AssertionError("delegate_task missing from tool definitions")


def _delegate_task_props(td: dict[str, Any]) -> dict[str, Any]:
    return td["function"]["parameters"]["properties"]["tasks"]["items"]["properties"]


PROFILES_CFG = [
    {"name": "coder", "description": "Writes code and tests."},
    {"name": "researcher", "description": "Investigates specs and docs."},
]
OPTIONS_CFG = [
    {"name": "fast", "description": "Low-latency route", "model": "fast-m"},
    {"name": "deep", "description": "High-reasoning route", "model": "deep-m"},
]


# ── 1. _probe_schema_extension (Task 2.1) ────────────────────────────────────


def test_probe_schema_extension_clean_empty_and_declared_parameters():
    probe = delegation_routes._probe_schema_extension

    class CleanEmpty(DelegationProvider):
        @property
        def name(self) -> str:
            return "clean_empty"

        def route_task(self, task, config):
            return {}

    params, addendum, ok = probe(CleanEmpty(), {})
    assert (params, addendum, ok) == ({}, "", True)

    provider = ProfileRoutesProbeProvider()
    cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    params, addendum, ok = probe(provider, cfg)
    assert ok is True
    assert set(params) == {"profile"}
    assert params["profile"]["enum"] == ["coder", "researcher"]
    assert "profile" in addendum

    with _registered_provider(provider):
        ext_params, ext_addendum = delegation_routes.schema_extension(cfg)
    assert (ext_params, ext_addendum) == (params, addendum)


def test_probe_schema_extension_raising_and_non_mapping_provider(monkeypatch):
    probe = delegation_routes._probe_schema_extension

    class RaisingParams(DelegationProvider):
        @property
        def name(self) -> str:
            return "raising_params"

        def task_parameters(self, config):
            raise RuntimeError("boom in task_parameters")

        def description(self, config) -> str:
            return "Guidance still returned"

        def route_task(self, task, config):
            return {}

    params, addendum, ok = probe(RaisingParams(), {})
    assert params == {} and addendum == "Guidance still returned" and ok is False

    class NonMappingParams(DelegationProvider):
        @property
        def name(self) -> str:
            return "non_mapping"

        def task_parameters(self, config):
            return ["not", "a", "dict"]  # type: ignore[return-value]

        def route_task(self, task, config):
            return {}

    params, addendum, ok = probe(NonMappingParams(), {})
    assert params == {} and addendum == "" and ok is False

    class RaisingDescription(DelegationProvider):
        @property
        def name(self) -> str:
            return "raising_desc"

        def task_parameters(self, config):
            return {"tier": {"type": "string", "enum": ["a", "b"]}, "goal": {"type": "string"}}

        def description(self, config) -> str:
            raise ValueError("boom in description")

        def route_task(self, task, config):
            return {}

    params, addendum, ok = probe(RaisingDescription(), {})
    assert set(params) == {"tier"} and addendum == "" and ok is False

    # Public schema_extension keeps its 2-tuple signature and _active_provider hook intact.
    monkeypatch.setattr(delegation_routes, "_active_provider", lambda cfg: RaisingDescription())
    assert delegation_routes.schema_extension({}) == ({"tier": {"type": "string", "enum": ["a", "b"]}}, "")


# ── 2. build_delegate_task_definition (Task 2.2) ─────────────────────────────


def test_build_delegate_task_definition_normal_and_targeted_backend(tmp_path, monkeypatch):
    build_def = delegate_task_tool.build_delegate_task_definition
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {
            "profile_routes": {"profiles": PROFILES_CFG},
            "model_map": {"options": OPTIONS_CFG},
        },
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg) as (home, _):
        with _registered_provider(ProfileRoutesProbeProvider()), _registered_provider(ModelMapProbeProvider()):
            normal_defs = tool_schemas.get_tool_definitions(
                enabled_toolsets=["delegation", "terminal"], quiet_mode=True
            )
            _, expected_profile_td = _delegate_entry(normal_defs)
            available_names = {(t.get("function") or {}).get("name", "") for t in normal_defs}

            built_default_arg = build_def(available=available_names)
            assert built_default_arg == expected_profile_td

            # Switch global config to model_map, then build explicitly for profile_routes:
            # output MUST still match the profile_routes definition byte-for-byte.
            _write_config(home, {**delegation_cfg, "backend": "model_map"})
            tool_schemas._clear_tool_defs_cache()
            targeted_profile_td = build_def(backend="profile_routes", available=available_names)
            assert json.dumps(targeted_profile_td, sort_keys=True) == json.dumps(expected_profile_td, sort_keys=True)

            targeted_model_td = build_def(backend="model_map", available=available_names)
            assert "option" in _delegate_task_props(targeted_model_td)
            assert "profile" not in _delegate_task_props(targeted_model_td)


def test_build_delegate_task_definition_sibling_rewrite_and_inline_parity(tmp_path, monkeypatch):
    from agent.oneshot_footprint import oneshot_tool_schemas

    build_def = delegate_task_tool.build_delegate_task_definition
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg):
        with _registered_provider(ProfileRoutesProbeProvider()):
            # Without clarify/memory/cronjob_manage in available, _rewrite_delegate_task trims/drops restrictions.
            narrow_defs = tool_schemas.get_tool_definitions(
                enabled_toolsets=["delegation", "terminal"], quiet_mode=True
            )
            _, expected_narrow = _delegate_entry(narrow_defs)
            narrow_names = {(t.get("function") or {}).get("name", "") for t in narrow_defs}
            assert build_def(backend="profile_routes", available=narrow_names, inline=False) == expected_narrow

            _, expected_inline = _delegate_entry(oneshot_tool_schemas(narrow_defs))
            built_inline = build_def(backend="profile_routes", available=narrow_names, inline=True)
            assert json.dumps(built_inline, sort_keys=True) == json.dumps(expected_inline, sort_keys=True)
            assert delegate_task_tool._ONESHOT_DESCRIPTION_DELIVERY in built_inline["function"]["description"]
            assert "action" not in built_inline["function"]["parameters"]["properties"]


# ── 3. Build-time prevention across all 3 build sites (Tasks 2.3 & 2.4) ──────


def test_build_prevention_unavailable_or_raising_backend_omits_pin_and_fails_closed(tmp_path, monkeypatch):
    class RaisingBackend(DelegationProvider):
        @property
        def name(self) -> str:
            return "raising_backend"

        def task_parameters(self, config):
            raise RuntimeError("schema hook boom")

        def route_task(self, task, config):
            return {}

    # Case A: missing/uninstalled plugin
    with _isolated_delegation_home(tmp_path / "missing", monkeypatch, {"backend": "profile_routes"}):
        store = _PinStore()
        agent = _build_agent(session_id="s-missing", store=store)
        assert agent._delegation_backend == ""
        assert delegation_backends.built_backend_for_tools(agent.tools) == ""
        _, td = _delegate_entry(agent.tools)
        assert "profile" not in _delegate_task_props(td)
        tool_snapshot.persist_agent_tool_names(agent)
        assert "delegation_backend" not in store.pins["s-missing"]
        assert {"version", "tools"} <= set(store.pins["s-missing"]) <= {
            "version",
            "tools",
            "memory_provider_tool_names",
        }

        # Fail-closed routing while backend remains uninstalled
        routes, err = delegation_routes.resolve_task_routes([{"goal": "run"}], {"backend": "profile_routes"}, agent)
        assert routes == [] and err is not None and "'profile_routes' is not installed" in err

        # Site 2: refresh_agent_mcp_tools plain rebuild while still missing keeps ""
        tool_snapshot.refresh_agent_mcp_tools(agent, quiet_mode=True)
        assert agent._delegation_backend == ""

        # Site 3: acp_adapter._register_session_mcp_servers while backend missing records ""
        from acp_adapter.server import HermesACPAgent

        server = object.__new__(HermesACPAgent)
        state = types.SimpleNamespace(session_id="acp-missing", cwd=str(tmp_path), agent=agent)
        monkeypatch.setattr("tools.mcp.manager.register_mcp_servers", lambda cfgs: None)
        monkeypatch.setattr("acp_adapter.server._mcp_server_config", lambda s: {"command": "noop"})
        dummy_server = types.SimpleNamespace(name="dummy")
        asyncio.run(server._register_session_mcp_servers(state, [dummy_server]))  # type: ignore[arg-type]
        assert agent._delegation_backend == ""

    # Case B: registered but is_available() == False
    with _isolated_delegation_home(tmp_path / "unavail", monkeypatch, {"backend": "profile_routes"}):
        with _registered_provider(ProfileRoutesProbeProvider(available=False)):
            agent = _build_agent(session_id="s-unavail")
            assert agent._delegation_backend == ""
            routes, err = delegation_routes.resolve_task_routes([{"goal": "run"}], {"backend": "profile_routes"}, agent)
            assert routes == [] and err is not None and "unavailable here" in err

    # Case C: bundled default disabled
    with _isolated_delegation_home(
        tmp_path / "disabled", monkeypatch, {"backend": "default"}, disabled_plugins=("delegation/default",)
    ):
        agent = _build_agent(session_id="s-disabled")
        assert agent._delegation_backend == ""

    # Case D: provider available, but schema hook raises -> keep base delegate_task without pinning backend
    with _isolated_delegation_home(tmp_path / "raising", monkeypatch, {"backend": "raising_backend"}):
        with _registered_provider(RaisingBackend()):
            store = _PinStore()
            agent = _build_agent(session_id="s-raising", store=store)
            assert agent._delegation_backend == ""
            assert any((t.get("function") or {}).get("name") == "delegate_task" for t in agent.tools)
            tool_snapshot.persist_agent_tool_names(agent)
            assert "delegation_backend" not in store.pins["s-raising"]


def test_build_prevention_available_backend_pins_and_absent_delegate_task_never_pins(tmp_path, monkeypatch):
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg):
        with _registered_provider(ProfileRoutesProbeProvider()):
            store = _PinStore()
            agent = _build_agent(session_id="s-ok", store=store)
            assert agent._delegation_backend == "profile_routes"
            _, td = _delegate_entry(agent.tools)
            assert "profile" in _delegate_task_props(td)
            tool_snapshot.persist_agent_tool_names(agent)
            assert store.pins["s-ok"]["delegation_backend"] == "profile_routes"

            # Agent built WITHOUT delegate_task must NOT adopt a non-empty backend (None == None guard).
            no_delegate = _build_agent(session_id="s-nodelegate", enabled_toolsets=["terminal"])
            assert all((t.get("function") or {}).get("name") != "delegate_task" for t in no_delegate.tools)
            assert no_delegate._delegation_backend == ""
            assert delegation_backends.built_backend_for_tools(no_delegate.tools) == ""
            delegation_backends.adopt_built_backend(no_delegate, [], "profile_routes")
            assert no_delegate._delegation_backend == ""


def test_refresh_agent_mcp_tools_undo_captures_built_backend_and_preserve_prefix_skips_probe(
    tmp_path, monkeypatch
):
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg):
        store = _PinStore()
        # Built while plugin is missing -> _delegation_backend == ""
        agent = _build_agent(session_id="s-refresh", store=store)
        assert agent._delegation_backend == ""
        tool_snapshot.persist_agent_tool_names(agent)
        assert "delegation_backend" not in store.pins["s-refresh"]

        counter = {"is_available": 0, "task_parameters": 0, "description": 0}
        provider = ProfileRoutesProbeProvider(counter=counter)
        with _registered_provider(provider):
            tool_schemas._clear_tool_defs_cache()

            # preserve_prefix=True: prefix_registered is not None -> built_backend_for_tools MUST NOT run!
            probe_calls = []
            orig_built = delegation_backends.built_backend_for_tools
            monkeypatch.setattr(
                delegation_backends,
                "built_backend_for_tools",
                lambda defs: (probe_calls.append(1), orig_built(defs))[1],
            )
            tool_snapshot.refresh_agent_mcp_tools(agent, quiet_mode=True, preserve_prefix=True)
            assert probe_calls == []
            assert agent._delegation_backend == ""

            # Plain rebuild (preserve_prefix=False) with undo dict: adopts "profile_routes" atomically
            # inside _publish_tool_snapshot so undo_tool_refresh snapshots before="" and after="profile_routes".
            undo: dict[str, Any] = {}
            tool_snapshot.refresh_agent_mcp_tools(agent, quiet_mode=True, preserve_prefix=False, undo=undo)
            assert len(probe_calls) == 1
            assert agent._delegation_backend == "profile_routes"
            assert "profile" in _delegate_task_props(_delegate_entry(agent.tools)[1])
            assert store.pins["s-refresh"]["delegation_backend"] == "profile_routes"
            assert undo["before"].get("_delegation_backend") == ""
            assert undo["after"].get("_delegation_backend") == "profile_routes"

            # Seed _delegation_pin_check_state to confirm undo_tool_refresh clears it on rollback.
            agent._delegation_pin_check_state = ("sentinel",)
            tool_snapshot.undo_tool_refresh(agent, undo)
            assert agent._delegation_backend == ""
            assert "profile" not in _delegate_task_props(_delegate_entry(agent.tools)[1])
            assert getattr(agent, "_delegation_pin_check_state", None) is None
            assert "delegation_backend" not in store.pins["s-refresh"]


# ── 4. Self-healing on restore_agent_tool_prefix (Tasks 2.3 & 2.4) ───────────


@pytest.mark.parametrize(
    ("backend_name", "param_key", "provider_factory", "backends_block"),
    [
        (
            "profile_routes",
            "profile",
            ProfileRoutesProbeProvider,
            {"profile_routes": {"profiles": PROFILES_CFG}},
        ),
        (
            "model_map",
            "option",
            ModelMapProbeProvider,
            {"model_map": {"options": OPTIONS_CFG}},
        ),
    ],
)
def test_restore_heals_preexisting_poisoned_pins_profile_routes_and_model_map(
    tmp_path, monkeypatch, backend_name, param_key, provider_factory, backends_block
):
    """Simulates production poisoned pins (9fc76ae5..., c83b1176c301, 27e20923edd1):
    same_code=True, saved pin has delegation_backend=<backend> while delegate_task is base-only."""
    breaks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "hermes_cli.observability.shared_metrics_efficiency.record_cache_break",
        lambda ag, cause: breaks.append((getattr(ag, "session_id", ""), cause)),
    )
    delegation_cfg = {"backend": backend_name, "backends": backends_block}
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg):
        # Build base tools while plugin is NOT registered to construct an authentic poisoned pin.
        initial = _build_agent(session_id=f"poisoned-{backend_name}")
        orig_idx, base_delegate = _delegate_entry(initial.tools)
        assert param_key not in _delegate_task_props(base_delegate)

        # Customize sibling tool bytes in the pin to verify non-delegate_task entries stay byte-identical.
        pinned_tools = json.loads(json.dumps(initial.tools))
        sibling_idx = next(i for i, t in enumerate(pinned_tools) if i != orig_idx)
        pinned_tools[sibling_idx]["function"]["description"] = "PINNED_SIBLING_BYTES_SENTINEL"
        poisoned_pin = {
            "version": tool_snapshot.tool_pin_version(),
            "tools": pinned_tools,
            "delegation_backend": backend_name,
        }

        # Now install/register the backend plugin and resume on the SAME code version.
        with _registered_provider(provider_factory()):
            tool_schemas._clear_tool_defs_cache()
            store = _PinStore()
            resumed = _build_agent(session_id=f"poisoned-{backend_name}", store=store)
            tool_snapshot.restore_agent_tool_prefix(resumed, poisoned_pin)

            healed_idx, healed_delegate = _delegate_entry(resumed.tools)
            assert healed_idx == orig_idx
            assert param_key in _delegate_task_props(healed_delegate)
            assert resumed.tools[sibling_idx]["function"]["description"] == "PINNED_SIBLING_BYTES_SENTINEL"
            assert resumed._delegation_backend == backend_name
            assert breaks == [(f"poisoned-{backend_name}", "toolset_change")]
            assert store.writes == 1
            healed_pin = store.pins[f"poisoned-{backend_name}"]
            assert healed_pin["delegation_backend"] == backend_name
            assert param_key in _delegate_task_props(_delegate_entry(healed_pin["tools"])[1])

            # Subsequent turn restoring from healed_pin: zero cache breaks, zero DB rewrites, byte-identical!
            breaks.clear()
            writes_before = store.writes
            next_turn_agent = _build_agent(session_id=f"poisoned-{backend_name}", store=store)
            tool_snapshot.restore_agent_tool_prefix(next_turn_agent, healed_pin)
            assert next_turn_agent.tools == healed_pin["tools"]
            assert next_turn_agent._delegation_backend == backend_name
            assert breaks == []
            assert store.writes == writes_before


def test_restore_heals_unbuilt_session_and_handles_same_code_false_or_still_unavailable(
    tmp_path, monkeypatch
):
    breaks: list[str] = []
    monkeypatch.setattr(
        "hermes_cli.observability.shared_metrics_efficiency.record_cache_break",
        lambda ag, cause: breaks.append(cause),
    )
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg):
        store = _PinStore()
        unbuilt = _build_agent(session_id="s-unbuilt", store=store)
        tool_snapshot.persist_agent_tool_names(unbuilt)
        unbuilt_pin = store.pins["s-unbuilt"]
        assert "delegation_backend" not in unbuilt_pin

        # 1. Restore while plugin is STILL missing: pinned array untouched, zero cache breaks, zero DB writes.
        writes_before = store.writes
        still_down = _build_agent(session_id="s-unbuilt", store=store)
        tool_snapshot.restore_agent_tool_prefix(still_down, unbuilt_pin)
        assert still_down.tools == unbuilt_pin["tools"]
        assert still_down._delegation_backend == ""
        assert breaks == [] and store.writes == writes_before

        # 1b. Restore while provider is registered & available, but raises in task_parameters():
        # MUST leave pinned array untouched without cache churn or DB writes.
        class RaisingProfileRoutes(DelegationProvider):
            @property
            def name(self) -> str:
                return "profile_routes"

            def task_parameters(self, config):
                raise RuntimeError("transient provider hook failure during restore")

            def route_task(self, task, config):
                return {}

        with _registered_provider(RaisingProfileRoutes()):
            tool_schemas._clear_tool_defs_cache()
            writes_before_raise = store.writes
            raising_restore = _build_agent(session_id="s-unbuilt", store=store)
            tool_snapshot.restore_agent_tool_prefix(raising_restore, unbuilt_pin)
            assert raising_restore.tools == unbuilt_pin["tools"]
            assert raising_restore._delegation_backend == ""
            assert breaks == [] and store.writes == writes_before_raise

        # 2. Upgrade path (same_code=False) with poisoned pin while plugin is STILL missing:
        # MUST NOT carry stale poisoned saved["delegation_backend"]; adopts fresh_backend ("").
        # (Also documents findings-proposal-v4 N6: same_code=False always adopts fresh_backend.)
        old_poisoned = {
            "version": "old-version-0.23.4",
            "tools": unbuilt_pin["tools"],
            "delegation_backend": "profile_routes",
        }
        upgraded = _build_agent(session_id="s-upgraded", store=store)
        tool_snapshot.restore_agent_tool_prefix(upgraded, old_poisoned)
        assert upgraded._delegation_backend == ""
        assert "delegation_backend" not in store.pins["s-upgraded"]

        # 3. Now plugin lands on same_code=True -> unbuilt session heals, adopts & persists delegation_backend!
        with _registered_provider(ProfileRoutesProbeProvider()):
            tool_schemas._clear_tool_defs_cache()
            breaks.clear()
            recovered = _build_agent(session_id="s-unbuilt", store=store)
            tool_snapshot.restore_agent_tool_prefix(recovered, unbuilt_pin)
            assert "profile" in _delegate_task_props(_delegate_entry(recovered.tools)[1])
            assert recovered._delegation_backend == "profile_routes"
            assert store.pins["s-unbuilt"]["delegation_backend"] == "profile_routes"
            assert breaks == ["toolset_change"]


def test_restore_delegation_heal_preserves_memory_provider_tool_names(tmp_path, monkeypatch):
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    mem_tool = {
        "type": "function",
        "function": {
            "name": "mem_custom_recall",
            "description": "Recall from external memory provider",
            "parameters": {"type": "object", "properties": {}},
        },
    }

    class _FakeMemMgr:
        def has_tool(self, name: str) -> bool:
            return name == "mem_custom_recall"

        def get_all_tool_schemas(self):
            return [mem_tool["function"]]

    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg):
        base_agent = _build_agent(session_id="s-mem", enabled_toolsets=["delegation", "terminal", "memory"])
        pinned_tools = [*json.loads(json.dumps(base_agent.tools)), mem_tool]
        # Include stale "dead_mem_tool" in saved memory_provider_tool_names to verify saved_mem != reconciled_mem
        # AND reconciled_mem preservation alongside delegation healing!
        poisoned_pin = {
            "version": tool_snapshot.tool_pin_version(),
            "tools": pinned_tools,
            "delegation_backend": "profile_routes",
            "memory_provider_tool_names": ["dead_mem_tool", "mem_custom_recall"],
        }

        with _registered_provider(ProfileRoutesProbeProvider()):
            tool_schemas._clear_tool_defs_cache()
            store = _PinStore()
            resumed = _build_agent(
                session_id="s-mem", store=store, enabled_toolsets=["delegation", "terminal", "memory"]
            )
            resumed._memory_manager = _FakeMemMgr()
            resumed.tools = [*resumed.tools, mem_tool]
            resumed.valid_tool_names.add("mem_custom_recall")
            resumed._memory_provider_tool_names = {"mem_custom_recall"}

            tool_snapshot.restore_agent_tool_prefix(resumed, poisoned_pin)
            assert resumed._delegation_backend == "profile_routes"
            assert "profile" in _delegate_task_props(_delegate_entry(resumed.tools)[1])
            assert resumed._memory_provider_tool_names == {"mem_custom_recall"}
            assert any((t.get("function") or {}).get("name") == "mem_custom_recall" for t in resumed.tools)
            saved_after = store.pins["s-mem"]
            assert saved_after["delegation_backend"] == "profile_routes"
            assert saved_after["memory_provider_tool_names"] == ["mem_custom_recall"]


def test_empty_to_populated_backend_config_heals_on_restore_and_warm_turn(tmp_path, monkeypatch):
    breaks: list[str] = []
    monkeypatch.setattr(
        "hermes_cli.observability.shared_metrics_efficiency.record_cache_break",
        lambda ag, cause: breaks.append(cause),
    )
    empty_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": []}},
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, empty_cfg) as (home, _):
        with _registered_provider(ProfileRoutesProbeProvider()):
            store = _PinStore()
            resident = _build_agent(session_id="s-empty", store=store)
            assert resident._delegation_backend == "profile_routes"
            assert "profile" not in _delegate_task_props(_delegate_entry(resident.tools)[1])
            tool_snapshot.persist_agent_tool_names(resident)
            empty_pin = store.pins["s-empty"]
            assert empty_pin["delegation_backend"] == "profile_routes"

            # Populate routes in config.yaml
            _write_config(
                home,
                {"backend": "profile_routes", "backends": {"profile_routes": {"profiles": PROFILES_CFG}}},
            )
            tool_schemas._clear_tool_defs_cache()

            # A. Restore path heals once
            resumed = _build_agent(session_id="s-empty-restore", store=store)
            tool_snapshot.restore_agent_tool_prefix(resumed, empty_pin)
            assert "profile" in _delegate_task_props(_delegate_entry(resumed.tools)[1])
            assert breaks == ["toolset_change"]

            # B. Warm resident turn start heals once
            breaks.clear()
            assert delegation_backends.apply_requested_tool_rebuild(resident) is True
            assert "profile" in _delegate_task_props(_delegate_entry(resident.tools)[1])
            assert breaks == ["toolset_change"]
            assert "profile" in _delegate_task_props(_delegate_entry(store.pins["s-empty"]["tools"])[1])

            # Second warm turn: already healed -> returns False, zero additional cache breaks
            breaks.clear()
            assert delegation_backends.apply_requested_tool_rebuild(resident) is False
            assert breaks == []


def test_cross_backend_poisoned_pin_heals_for_pinned_backend_and_preserves_inline_mode(
    tmp_path, monkeypatch
):
    """Poisoned pin names backend A (profile_routes) with inline/oneshot delivery mode, while global
    config.yaml has moved to backend B (model_map). Restore MUST heal specifically for profile_routes
    and keep the inline oneshot delegate_task variant."""
    initial_cfg = {"backend": "profile_routes", "backends": {"profile_routes": {"profiles": PROFILES_CFG}}}
    with _isolated_delegation_home(tmp_path, monkeypatch, initial_cfg) as (home, _):
        # Build inline/oneshot base pin while profile_routes is missing
        inline_agent = _build_agent(session_id="s-cross-inline", oneshot=True)
        _, base_inline_td = _delegate_entry(inline_agent.tools)
        assert delegate_task_tool._ONESHOT_DESCRIPTION_DELIVERY in base_inline_td["function"]["description"]
        assert "profile" not in _delegate_task_props(base_inline_td)
        poisoned_inline_pin = {
            "version": tool_snapshot.tool_pin_version(),
            "tools": json.loads(json.dumps(inline_agent.tools)),
            "delegation_backend": "profile_routes",
        }

        # Now install BOTH profile_routes and model_map, and switch global config.yaml to model_map!
        _write_config(
            home,
            {
                "backend": "model_map",
                "backends": {
                    "profile_routes": {"profiles": PROFILES_CFG},
                    "model_map": {"options": OPTIONS_CFG},
                },
            },
        )
        with _registered_provider(ProfileRoutesProbeProvider()), _registered_provider(ModelMapProbeProvider()):
            tool_schemas._clear_tool_defs_cache()
            store = _PinStore()
            # Fresh agent is built in non-oneshot background mode on model_map (fresh_delegate has `option`, not inline).
            fresh = _build_agent(session_id="s-cross-inline", store=store, oneshot=False)
            assert "option" in _delegate_task_props(_delegate_entry(fresh.tools)[1])

            tool_snapshot.restore_agent_tool_prefix(fresh, poisoned_inline_pin)
            _, healed_td = _delegate_entry(fresh.tools)
            props = _delegate_task_props(healed_td)
            assert "profile" in props and "option" not in props
            assert fresh._delegation_backend == "profile_routes"
            assert delegate_task_tool._ONESHOT_DESCRIPTION_DELIVERY in healed_td["function"]["description"]
            assert "action" not in healed_td["function"]["parameters"]["properties"]
            assert fresh._delegation_inline is True


# ── 5. Warm resident turn healing, lock safety, concurrency & undo fencing ───


def test_warm_turn_heal_does_not_deadlock_real_agent_tools_lock(tmp_path, monkeypatch):
    """Exercises the real non-reentrant _agent_tools_lock and real SQLite persistence write."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_read import session_row
    from tests.fixtures.storage_seed import seed_session

    breaks: list[str] = []
    monkeypatch.setattr(
        "hermes_cli.observability.shared_metrics_efficiency.record_cache_break",
        lambda ag, cause: breaks.append(cause),
    )
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg) as (home, _):
        db = open_persistence(profile_scope(home=home))
        try:
            seed_session(db, "s-real-lock", "cli")
            agent = _build_agent(session_id="s-real-lock", oneshot=True)
            agent._session_db = agent.persistence = db
            assert agent._delegation_backend == ""
            tool_snapshot.persist_agent_tool_names(agent)

            with _registered_provider(ProfileRoutesProbeProvider()):
                tool_schemas._clear_tool_defs_cache()

                # Background forks and delegated children MUST skip turn-start healing.
                agent._turn_origin = "btw"
                assert delegation_backends.apply_requested_tool_rebuild(agent) is False
                agent._turn_origin = None
                agent._delegate_depth = 1
                assert delegation_backends.apply_requested_tool_rebuild(agent) is False
                agent._delegate_depth = 0
                assert agent._delegation_backend == ""

                # Run real top-level turn-start heal inside a thread with a strict timeout to catch deadlocks.
                outcome: dict[str, Any] = {}

                def _run_heal():
                    outcome["changed"] = delegation_backends.apply_requested_tool_rebuild(agent)

                worker = threading.Thread(target=_run_heal, daemon=True)
                worker.start()
                worker.join(timeout=5.0)
                assert not worker.is_alive(), "Deadlock detected on non-reentrant _agent_tools_lock!"
                assert outcome["changed"] is True
                assert agent._delegation_backend == "profile_routes"
                _, healed_td = _delegate_entry(agent.tools)
                assert "profile" in _delegate_task_props(healed_td)
                assert delegate_task_tool._ONESHOT_DESCRIPTION_DELIVERY in healed_td["function"]["description"]
                assert agent._delegation_inline is True
                assert breaks == ["toolset_change"]

                persisted = json.loads(session_row(db, "s-real-lock")["tool_names"])
                assert persisted["delegation_backend"] == "profile_routes"
                assert "profile" in _delegate_task_props(_delegate_entry(persisted["tools"])[1])
        finally:
            close_fn = getattr(db, "close", None)
            if callable(close_fn):
                close_fn()


def test_warm_turn_heal_preserves_concurrent_tool_publish(tmp_path, monkeypatch):
    """If another tool is published/moved concurrently between _heal_agent_delegation_tool's
    initial snapshot and _agent_tools_lock acquisition, the in-place swap MUST preserve it."""
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    concurrent_tool = {
        "type": "function",
        "function": {
            "name": "mcp__late__concurrent_tool",
            "description": "Published concurrently while heal was building delegate_task",
            "parameters": {"type": "object", "properties": {}},
        },
    }
    prepend_tool = {
        "type": "function",
        "function": {
            "name": "mcp__late__prepended_slot_shift",
            "description": "Shifts delegate_task slot index before lock acquisition",
            "parameters": {"type": "object", "properties": {}},
        },
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg):
        store = _PinStore()
        agent = _build_agent(session_id="s-concurrent", store=store)
        assert agent._delegation_backend == ""

        with _registered_provider(ProfileRoutesProbeProvider()):
            tool_schemas._clear_tool_defs_cache()
            real_build = delegate_task_tool.build_delegate_task_definition

            def _build_with_concurrent_publish(*args, **kwargs):
                healed_td = real_build(*args, **kwargs)
                with tool_snapshot._agent_tools_lock:
                    agent.tools = [prepend_tool, *agent.tools, concurrent_tool]
                    agent.valid_tool_names = {
                        (t.get("function") or {}).get("name", "") for t in agent.tools
                    }
                return healed_td

            monkeypatch.setattr(
                delegate_task_tool, "build_delegate_task_definition", _build_with_concurrent_publish
            )
            assert delegation_backends.apply_requested_tool_rebuild(agent) is True

            names_in_order = [(t.get("function") or {}).get("name") for t in agent.tools]
            assert names_in_order[0] == "mcp__late__prepended_slot_shift"
            assert names_in_order[-1] == "mcp__late__concurrent_tool"
            assert "mcp__late__concurrent_tool" in agent.valid_tool_names
            assert "mcp__late__prepended_slot_shift" in agent.valid_tool_names
            assert "profile" in _delegate_task_props(_delegate_entry(agent.tools)[1])
            assert agent._delegation_backend == "profile_routes"


def test_warm_turn_heal_fences_stale_undo_tool_refresh(tmp_path, monkeypatch):
    """A stale undo token captured by an earlier refresh_agent_mcp_tools MUST NOT revert
    a subsequent warm-turn heal."""
    empty_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": []}},
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, empty_cfg) as (home, _):
        with _registered_provider(ProfileRoutesProbeProvider()):
            store = _PinStore()
            agent = _build_agent(session_id="s-undo-fence", store=store)
            undo: dict[str, Any] = {}
            tool_snapshot.refresh_agent_mcp_tools(agent, quiet_mode=True, preserve_prefix=False, undo=undo)
            assert undo and "profile" not in _delegate_task_props(_delegate_entry(agent.tools)[1])

            # Populate profiles and trigger warm-turn heal
            _write_config(
                home,
                {"backend": "profile_routes", "backends": {"profile_routes": {"profiles": PROFILES_CFG}}},
            )
            tool_schemas._clear_tool_defs_cache()
            assert delegation_backends.apply_requested_tool_rebuild(agent) is True
            healed_tools_snapshot = list(agent.tools)
            assert "profile" in _delegate_task_props(_delegate_entry(healed_tools_snapshot)[1])

            # Attempting to undo the earlier refresh MUST be a complete no-op.
            tool_snapshot.undo_tool_refresh(agent, undo)
            assert agent.tools == healed_tools_snapshot
            assert "profile" in _delegate_task_props(_delegate_entry(agent.tools)[1])
            assert agent._delegation_backend == "profile_routes"


def test_warm_turn_healthy_fast_path_skips_provider_hooks_on_second_turn(tmp_path, monkeypatch):
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    counter = {"is_available": 0, "task_parameters": 0, "description": 0}
    provider = ProfileRoutesProbeProvider(counter=counter)
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg):
        with _registered_provider(provider), _registered_provider(ModelMapProbeProvider()):
            store = _PinStore()
            agent = _build_agent(session_id="s-fast-path", store=store)
            assert agent._delegation_backend == "profile_routes"
            # Build time cleared `_delegation_pin_check_state`; reset counters before turn 1.
            for k in counter:
                counter[k] = 0

            # Turn 1: verifies once and caches (reg_gen, cfg_ver, current_delegate, target_hint).
            assert delegation_backends.apply_requested_tool_rebuild(agent) is False
            turn1_Snapshot = dict(counter)
            assert turn1_Snapshot["task_parameters"] == 1

            # Turn 2 & Turn 3 (unchanged reg_gen, cfg_ver, pinned_backend, and delegate_task ref):
            # ZERO provider hook calls!
            assert delegation_backends.apply_requested_tool_rebuild(agent) is False
            assert delegation_backends.apply_requested_tool_rebuild(agent) is False
            assert counter == turn1_Snapshot

            # Queued --now switch supersedes healing, rebuilds tools, and clears _delegation_pin_check_state.
            delegation_backends.set_global_backend("default", session_key="s-fast-path", apply_now=True)
            assert delegation_backends.apply_requested_tool_rebuild(agent) is True
            assert agent._delegation_backend == "default"
            assert "profile" not in _delegate_task_props(_delegate_entry(agent.tools)[1])
            assert getattr(agent, "_delegation_pin_check_state", None) is None


# ── 6. Next-session isolation, prompt-cache preservation & fail-safe ─────────


def test_next_session_switch_isolation_and_healthy_prompt_cache_preservation(tmp_path, monkeypatch):
    breaks: list[str] = []
    monkeypatch.setattr(
        "hermes_cli.observability.shared_metrics_efficiency.record_cache_break",
        lambda ag, cause: breaks.append(cause),
    )
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {
            "profile_routes": {"profiles": PROFILES_CFG},
            "model_map": {"options": OPTIONS_CFG},
        },
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg) as (home, _):
        with _registered_provider(ProfileRoutesProbeProvider()), _registered_provider(ModelMapProbeProvider()):
            store = _PinStore()
            healthy = _build_agent(session_id="s-healthy", store=store)
            tool_snapshot.persist_agent_tool_names(healthy)
            original_pin = json.loads(json.dumps(store.pins["s-healthy"]))
            original_bytes = json.dumps(healthy.tools, sort_keys=True)

            # 1. Edit route descriptions & add a new profile in config.yaml on an already-healthy session:
            # MUST preserve pinned bytes verbatim with ZERO cache breaks on both warm turn and restore!
            edited_profiles = [
                {"name": "coder", "description": "UPDATED prose should not break cache."},
                {"name": "reviewer", "description": "Newly added profile."},
            ]
            _write_config(
                home,
                {
                    "backend": "profile_routes",
                    "backends": {
                        "profile_routes": {"profiles": edited_profiles},
                        "model_map": {"options": OPTIONS_CFG},
                    },
                },
            )
            tool_schemas._clear_tool_defs_cache()
            assert delegation_backends.apply_requested_tool_rebuild(healthy) is False
            assert json.dumps(healthy.tools, sort_keys=True) == original_bytes

            writes_before = store.writes
            resumed = _build_agent(session_id="s-healthy", store=store)
            tool_snapshot.restore_agent_tool_prefix(resumed, original_pin)
            assert json.dumps(resumed.tools, sort_keys=True) == original_bytes
            assert resumed._delegation_backend == "profile_routes"
            assert breaks == [] and store.writes == writes_before

            # 2. Intentional next-session switch (`delegation.backend: default`, then `model_map` WITHOUT --now):
            # Healthy session pinned to profile_routes keeps its bytes & routes on profile_routes;
            # healthy session pinned to default keeps its bytes & routes on default when switched to model_map!
            delegation_backends.set_global_backend("default", session_key="s-healthy", apply_now=False)
            tool_schemas._clear_tool_defs_cache()
            assert delegation_backends.apply_requested_tool_rebuild(healthy) is False
            resumed_after_switch = _build_agent(session_id="s-healthy", store=store)
            tool_snapshot.restore_agent_tool_prefix(resumed_after_switch, original_pin)
            assert json.dumps(resumed_after_switch.tools, sort_keys=True) == original_bytes
            assert resumed_after_switch._delegation_backend == "profile_routes"
            routes, err = delegation_routes.resolve_task_routes(
                [{"goal": "check route", "profile": "coder"}], {"backend": "default"}, resumed_after_switch
            )
            assert err is None and routes[0].backend == "profile_routes"

            # New session picks up "default"; switching global config to "model_map" without --now
            # leaves that "default"-pinned session untouched!
            default_sess = _build_agent(session_id="s-default-pinned", store=store)
            assert default_sess._delegation_backend == "default"
            tool_snapshot.persist_agent_tool_names(default_sess)
            default_pin = json.loads(json.dumps(store.pins["s-default-pinned"]))
            default_bytes = json.dumps(default_sess.tools, sort_keys=True)

            delegation_backends.set_global_backend("model_map", session_key="s-default-pinned", apply_now=False)
            tool_schemas._clear_tool_defs_cache()
            assert delegation_backends.apply_requested_tool_rebuild(default_sess) is False
            resumed_default = _build_agent(session_id="s-default-pinned", store=store)
            tool_snapshot.restore_agent_tool_prefix(resumed_default, default_pin)
            assert json.dumps(resumed_default.tools, sort_keys=True) == default_bytes
            assert resumed_default._delegation_backend == "default"
            assert breaks == []

            # Brand-new session after switch builds and pins model_map!
            brand_new = _build_agent(session_id="s-brand-new", store=store)
            assert brand_new._delegation_backend == "model_map"
            assert "option" in _delegate_task_props(_delegate_entry(brand_new.tools)[1])


def test_description_only_backend_heals_bare_base_and_ignores_prose_tweaks(tmp_path, monkeypatch):
    breaks: list[str] = []
    monkeypatch.setattr(
        "hermes_cli.observability.shared_metrics_efficiency.record_cache_break",
        lambda ag, cause: breaks.append(cause),
    )
    with _isolated_delegation_home(tmp_path, monkeypatch, {"backend": "prose_only"}):
        # Built while prose_only is missing -> bare base description ending with _DESCRIPTION_TAIL
        store = _PinStore()
        unbuilt = _build_agent(session_id="s-prose", store=store)
        _, bare_td = _delegate_entry(unbuilt.tools)
        assert bare_td["function"]["description"].rstrip().endswith(delegate_task_tool._DESCRIPTION_TAIL)
        poisoned_prose_pin = {
            "version": tool_snapshot.tool_pin_version(),
            "tools": json.loads(json.dumps(unbuilt.tools)),
            "delegation_backend": "prose_only",
        }

        provider = DescriptionOnlyProbeProvider("First guidance version.")
        with _registered_provider(provider):
            tool_schemas._clear_tool_defs_cache()
            resumed = _build_agent(session_id="s-prose", store=store)
            tool_snapshot.restore_agent_tool_prefix(resumed, poisoned_prose_pin)
            _, healed_td = _delegate_entry(resumed.tools)
            assert healed_td["function"]["description"].endswith("First guidance version.")
            assert breaks == ["toolset_change"]
            healed_pin = json.loads(json.dumps(store.pins["s-prose"]))
            healed_bytes = json.dumps(resumed.tools, sort_keys=True)

            # Updating the plugin's guidance text MUST NOT trigger another self-heal cache break!
            breaks.clear()
            provider.prose = "Updated guidance wording v2."
            tool_schemas._clear_tool_defs_cache()
            writes_before = store.writes
            resumed_v2 = _build_agent(session_id="s-prose", store=store)
            tool_snapshot.restore_agent_tool_prefix(resumed_v2, healed_pin)
            assert json.dumps(resumed_v2.tools, sort_keys=True) == healed_bytes
            assert delegation_backends.apply_requested_tool_rebuild(resumed_v2) is False
            assert breaks == [] and store.writes == writes_before


def test_defensive_failsafe_on_unexpected_reconcile_or_heal_error(tmp_path, monkeypatch):
    """Per findings-proposal-v4 N4: an unexpected internal raise during heal/reconcile must never
    abort restore_agent_tool_prefix or crash turn start."""
    breaks: list[str] = []
    monkeypatch.setattr(
        "hermes_cli.observability.shared_metrics_efficiency.record_cache_break",
        lambda ag, cause: breaks.append(cause),
    )
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg):
        base = _build_agent(session_id="s-failsafe")
        pinned_tools = json.loads(json.dumps(base.tools))
        sibling_idx = next(
            i for i, t in enumerate(pinned_tools) if (t.get("function") or {}).get("name") != "delegate_task"
        )
        pinned_tools[sibling_idx]["function"]["description"] = "PRESERVED_ON_FAILSAFE"
        poisoned_pin = {
            "version": tool_snapshot.tool_pin_version(),
            "tools": pinned_tools,
            "delegation_backend": "profile_routes",
        }

        with _registered_provider(ProfileRoutesProbeProvider()):
            tool_schemas._clear_tool_defs_cache()
            monkeypatch.setattr(
                delegate_task_tool,
                "build_delegate_task_definition",
                lambda **kw: (_ for _ in ()).throw(RuntimeError("unexpected schema builder failure")),
            )
            # Force fallback builder path during restore by passing a fresh agent whose delegate_task is inline
            resumed = _build_agent(session_id="s-failsafe", oneshot=True)
            tool_snapshot.restore_agent_tool_prefix(resumed, poisoned_pin)
            assert resumed.tools[sibling_idx]["function"]["description"] == "PRESERVED_ON_FAILSAFE"
            assert _delegate_entry(resumed.tools)[1] == _delegate_entry(pinned_tools)[1]
            assert breaks == []

            # Warm turn heal also fails safe without raising or breaking cache
            assert delegation_backends.apply_requested_tool_rebuild(base) is False
            assert _delegate_entry(base.tools)[1] == _delegate_entry(pinned_tools)[1]
            assert breaks == []


# ── 7. Delegation registry generation memo invalidation (Task 2.4) ───────────


def test_tool_defs_memo_invalidates_on_delegation_provider_registration(tmp_path, monkeypatch):
    """Hot-loading or unloading a delegation-only plugin (0 core tools registered, unchanged
    config.yaml) MUST invalidate tools.schemas.get_tool_definitions(quiet_mode=True)."""
    delegation_cfg = {
        "backend": "profile_routes",
        "backends": {"profile_routes": {"profiles": PROFILES_CFG}},
    }
    with _isolated_delegation_home(tmp_path, monkeypatch, delegation_cfg) as (home, _):
        cfg_stat_before = (home / "config.yaml").stat().st_mtime_ns
        reg_gen_before = registry._generation

        defs_before = tool_schemas.get_tool_definitions(
            enabled_toolsets=["delegation", "terminal"], quiet_mode=True, skip_tool_search_assembly=True
        )
        _, td_before = _delegate_entry(defs_before)
        assert "profile" not in _delegate_task_props(td_before)

        # Register delegation-only provider WITHOUT touching config.yaml or tools.registry.registry
        with _registered_provider(ProfileRoutesProbeProvider()):
            assert (home / "config.yaml").stat().st_mtime_ns == cfg_stat_before
            assert registry._generation == reg_gen_before

            defs_loaded = tool_schemas.get_tool_definitions(
                enabled_toolsets=["delegation", "terminal"], quiet_mode=True, skip_tool_search_assembly=True
            )
            _, td_loaded = _delegate_entry(defs_loaded)
            assert "profile" in _delegate_task_props(td_loaded)

        # Unloading/restoring also bumps delegation_registry.registry_generation() and invalidates memo
        defs_unloaded = tool_schemas.get_tool_definitions(
            enabled_toolsets=["delegation", "terminal"], quiet_mode=True, skip_tool_search_assembly=True
        )
        _, td_unloaded = _delegate_entry(defs_unloaded)
        assert "profile" not in _delegate_task_props(td_unloaded)
