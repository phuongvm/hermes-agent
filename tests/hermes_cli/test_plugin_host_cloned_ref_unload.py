"""Regression and contract tests for plugin-host GC-owned cloned provider reference survival
and targeted single-plugin live reload (`fix-plugin-host-cloned-ref-unload`).
"""

from __future__ import annotations

import gc
import io
import os
import sys
from pathlib import Path

import hermes_yaml as yaml
import pytest

from hermes_cli import plugins as plugins_mod
from hermes_cli.plugins import PluginManager, _reset_plugin_managers_for_tests
from tests.waiting import wait_until


def _configure_isolated_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: list[str],
    disabled: list[str] | None = None,
    isolation: str = "in_process",
) -> Path:
    home = tmp_path / ".hermes"
    (home / "plugins").mkdir(parents=True, exist_ok=True)
    empty_bundled = tmp_path / "bundled"
    empty_bundled.mkdir(exist_ok=True)
    cfg = {
        "plugins": {
            "enabled": list(enabled),
            "disabled": list(disabled or []),
            "isolation": isolation,
        }
    }
    (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "os-home"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(plugins_mod, "get_bundled_plugins_dir", lambda: empty_bundled)
    monkeypatch.setattr(PluginManager, "_scan_entry_points", lambda self: [])
    return home


def _write_plugin_files(
    home: Path,
    dir_name: str,
    body: str,
    *,
    manifest_extra: dict | None = None,
) -> Path:
    plugin_dir = home / "plugins" / dir_name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"name": dir_name, "version": "1.0.0"}
    if manifest_extra:
        manifest.update(manifest_extra)
    (plugin_dir / "plugin.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(body, encoding="utf-8")
    return plugin_dir


HOSTED_CONTEXT_ENGINE_BODY = """
from agent.context_engine import ContextEngine

class HostedTurnEngine(ContextEngine):
    context_length = 200000

    @property
    def name(self):
        return "hosted_ce"

    def update_from_response(self, usage):
        self.last_prompt_tokens = usage["prompt_tokens"]

    def should_compress(self, prompt_tokens=None):
        tokens = self.last_prompt_tokens if prompt_tokens is None else prompt_tokens
        return tokens >= 180000

    def compress(self, messages, current_tokens=None, **kw):
        self.compressed_at = current_tokens
        return messages[-1:]

def _ce_hook(**kwargs):
    return {"ce": "alive"}

def register(ctx):
    ctx.register_context_engine(HostedTurnEngine())
    ctx.register_hook("pre_llm_call", _ce_hook)
"""

OTHER_HOSTED_PLUGIN_V1 = """
def _other_hook(**kwargs):
    return {"other": "v1"}

def register(ctx):
    ctx.register_hook("post_llm_call", _other_hook)
"""

OTHER_HOSTED_PLUGIN_V2 = """
def _other_hook(**kwargs):
    return {"other": "v2"}

def register(ctx):
    ctx.register_hook("post_llm_call", _other_hook)
"""


def _make_in_memory_host_runtime():
    from hermes_cli.plugin_host_child import HostRuntime

    runtime = HostRuntime(io.BytesIO(b""), io.BytesIO())
    return runtime


def _stop_in_memory_host_runtime(runtime) -> None:
    try:
        runtime.op_shutdown({})
    finally:
        runtime.loop.call_soon_threadsafe(runtime.loop.stop)


def test_host_runtime_gc_owned_cloned_provider_survives_op_unload_with_owner_intact():
    """GC-owned provider objects returned by `_encode_result` survive `op_unload` with ownership
    intact, while plugin-registration-owned callbacks and shared provider singletons still evict."""
    from agent.context_engine import ContextEngine
    from hermes_cli.plugin_host_child import _EXECUTING_PLUGIN

    class LocalTurnEngine(ContextEngine):
        context_length = 128000
        observed_executing_plugin = None

        @property
        def name(self):
            return "local_ce"

        def update_from_response(self, usage):
            self.last_prompt_tokens = usage["prompt_tokens"]
            self.observed_executing_plugin = _EXECUTING_PLUGIN.get()[0]

        def should_compress(self, prompt_tokens=None):
            return False

        def compress(self, messages, current_tokens=None, **kw):
            return messages[-1:]

    runtime = _make_in_memory_host_runtime()
    try:
        runtime.loads["nerve_ce"] = 1
        owner = ("nerve_ce", 1)
        tool_desc = runtime.ref_for(owner, lambda: "ok", allow_objects=False)
        shared_desc = runtime.ref_for(owner, LocalTurnEngine(), allow_objects=True)
        assert tool_desc is not None and shared_desc is not None
        tool_ref = int(tool_desc["__callable__"])
        shared_ref = int(shared_desc["__object__"])

        clone_encoded = runtime.handle(
            "obj_invoke",
            {"ref": shared_ref, "method": "clone_for_agent", "args": [], "kwargs": {}},
            None,
        )
        clone_ref = int(clone_encoded["__object__"])

        assert clone_encoded["owner"] == owner
        assert clone_ref != shared_ref

        # Unloading the owning plugin evicts registration refs, NOT the GC-owned clone.
        runtime.op_release({"refs": [(shared_ref, False)]})
        assert runtime.op_unload({"plugin_key": "nerve_ce"})["held"]

        with pytest.raises(LookupError, match=f"callable {tool_ref} was released"):
            runtime.op_invoke({"ref": tool_ref, "args": [], "kwargs": {}})
        with pytest.raises(LookupError, match=f"object {shared_ref} was released"):
            runtime.op_obj_invoke({"ref": shared_ref, "method": "should_compress", "args": [], "kwargs": {}})

        assert clone_ref in runtime.refs
        assert runtime.owners.get(clone_ref) == owner

        runtime.handle(
            "obj_invoke",
            {
                "ref": clone_ref,
                "method": "update_from_response",
                "args": [{"prompt_tokens": 4321}],
                "kwargs": {},
            },
            None,
        )
        assert runtime.handle("obj_getattr", {"ref": clone_ref, "name": "last_prompt_tokens"}, None) == 4321
        assert runtime.handle("obj_getattr", {"ref": clone_ref, "name": "context_length"}, None) == 128000
        assert runtime.handle("obj_getattr", {"ref": clone_ref, "name": "observed_executing_plugin"}, None) == "nerve_ce"
    finally:
        _stop_in_memory_host_runtime(runtime)


def test_host_runtime_op_release_and_op_shutdown_reclaim_gc_owned_refs():
    """`op_release` drops individual GC-owned refs and `op_shutdown` clears all remaining tables."""
    from agent.context_engine import ContextEngine

    class LocalTurnEngine(ContextEngine):
        @property
        def name(self):
            return "local_ce"

        def update_from_response(self, usage):
            self.last_prompt_tokens = usage["prompt_tokens"]

        def should_compress(self, prompt_tokens=None):
            return False

        def compress(self, messages, current_tokens=None, **kw):
            return messages

    runtime = _make_in_memory_host_runtime()
    try:
        runtime.loads["nerve_ce"] = 1
        owner = ("nerve_ce", 1)
        shared_desc = runtime.ref_for(owner, LocalTurnEngine(), allow_objects=True)
        assert shared_desc is not None
        shared_ref = int(shared_desc["__object__"])

        clone_1 = int(
            runtime.op_obj_invoke({"ref": shared_ref, "method": "clone_for_agent", "args": [], "kwargs": {}})[
                "__object__"
            ]
        )
        clone_2 = int(
            runtime.op_obj_invoke({"ref": shared_ref, "method": "clone_for_agent", "args": [], "kwargs": {}})[
                "__object__"
            ]
        )
        runtime.op_release({"refs": [(shared_ref, False)]})
        assert runtime.op_unload({"plugin_key": "nerve_ce"})["held"]
        assert runtime.owners[clone_1] == runtime.owners[clone_2] == owner

        assert runtime.op_release({"refs": [(clone_1, True)]}) == []
        assert clone_1 not in runtime.refs
        assert clone_1 not in runtime.owners
        assert runtime.op_obj_getattr({"ref": clone_2, "name": "name"}) == "local_ce"

        with pytest.raises(LookupError, match=f"object {clone_1} was released"):
            runtime.op_obj_getattr({"ref": clone_1, "name": "name"})

        runtime.op_shutdown({})
        assert runtime.refs == {}
        assert runtime.owners == {}
    finally:
        _stop_in_memory_host_runtime(runtime)


@pytest.mark.platforms("any")
def test_cloned_hosted_context_engine_survives_unrelated_go_live_and_full_op_unload(tmp_path, monkeypatch):
    """End-to-end subprocess host test: a per-agent cloned ContextEngine survives both
    `load_and_go_live('other_plugin')` and explicit `discover_and_load(force=True)` (`op_unload`
    of its own plugin), and releases cleanly on proxy GC."""
    from hermes_cli.plugins import get_plugin_manager
    from hermes_cli.plugins_activation import load_and_go_live

    _reset_plugin_managers_for_tests()
    home = _configure_isolated_home(
        tmp_path,
        monkeypatch,
        enabled=["nerve_ce", "other_plugin"],
        isolation="host",
    )
    _write_plugin_files(home, "nerve_ce", HOSTED_CONTEXT_ENGINE_BODY)
    _write_plugin_files(home, "other_plugin", OTHER_HOSTED_PLUGIN_V1)

    manager = get_plugin_manager()
    try:
        manager.discover_and_load()
        assert manager._plugins["nerve_ce"].error is None
        assert manager._plugins["other_plugin"].error is None
        assert not any("nerve_ce" in mod for mod in sys.modules)

        clone = manager._context_engine.clone_for_agent()
        clone_ref = clone.__hermes_plugin_host_ref__.ref
        clone.update_from_response({"prompt_tokens": 111})
        assert clone.last_prompt_tokens == 111
        assert getattr(clone, "context_length") == 200000

        # 1. Updating/reloading an unrelated plugin mid-turn must not break the cloned engine.
        _write_plugin_files(home, "other_plugin", OTHER_HOSTED_PLUGIN_V2)
        load_and_go_live("other_plugin")

        clone.update_from_response({"prompt_tokens": 222})
        assert clone.last_prompt_tokens == 222
        assert getattr(clone, "context_length") == 200000
        assert clone.should_compress() is False
        msgs = [{"role": "user", "content": "m1"}, {"role": "user", "content": "m2"}]
        assert clone.compress(msgs, current_tokens=222) == [msgs[-1]]

        # 2. Even an explicit full `discover_and_load(force=True)` (which unloads `nerve_ce` in the host)
        # preserves the in-flight GC-owned clone and its accumulated state.
        manager.discover_and_load(force=True)

        assert clone.last_prompt_tokens == 222
        clone.update_from_response({"prompt_tokens": 333})
        assert clone.last_prompt_tokens == 333
        assert getattr(clone, "context_length") == 200000

        # The release worker can drain the queue before the next RPC. Check the host's verdict.
        host = manager._plugin_host()
        del clone
        gc.collect()

        def clone_released():
            try:
                host._call("obj_getattr", {"ref": clone_ref, "name": "name"})
            except LookupError as exc:
                return f"object {clone_ref} was released" in str(exc)
            return False

        wait_until(clone_released, what="host to release the collected clone")
        assert manager._context_engine.name == "hosted_ce"
    finally:
        host = getattr(manager, "_plugin_host_instance", None)
        _reset_plugin_managers_for_tests()
        if host is not None:
            host.shutdown()


def test_targeted_load_and_go_live_preserves_untouched_peer_plugin(tmp_path, monkeypatch):
    """`load_and_go_live('target_plugin')` reloads only `target_plugin`, leaving `peer_plugin`
    loaded without running its `on_unload` or re-importing its module, and newcomer activation
    fires `on_plugin_loaded` strictly for the newcomer."""
    from hermes_cli.plugins import get_plugin_manager
    from hermes_cli.plugins_activation import load_and_go_live

    _reset_plugin_managers_for_tests()
    home = _configure_isolated_home(
        tmp_path,
        monkeypatch,
        enabled=["peer_plugin", "target_plugin", "newcomer_plugin"],
    )
    tracker_file = tmp_path / "peer_events.log"
    _write_plugin_files(
        home,
        "peer_plugin",
        f"""
from pathlib import Path

LOG = Path({str(tracker_file)!r})
LOG.write_text((LOG.read_text(encoding="utf-8") if LOG.exists() else "") + "import\\n", encoding="utf-8")

def _peer_hook(**kwargs):
    return {{"peer": "ok"}}

def register(ctx):
    ctx.register_hook("pre_llm_call", _peer_hook)
    ctx.on_unload(lambda: LOG.write_text(LOG.read_text(encoding="utf-8") + "unload\\n", encoding="utf-8"))
""",
    )
    _write_plugin_files(
        home,
        "target_plugin",
        """
VERSION = "v1"
def _target_hook(**kwargs):
    return {"target": VERSION}
def register(ctx):
    ctx.register_hook("post_llm_call", _target_hook)
""",
    )

    manager = get_plugin_manager()
    try:
        manager.discover_and_load()
        peer_mod_before = manager._plugins["peer_plugin"].module
        target_mod_before = manager._plugins["target_plugin"].module
        assert peer_mod_before is not None and target_mod_before is not None
        assert tracker_file.read_text(encoding="utf-8").splitlines() == ["import"]

        loaded_events: list[list[dict]] = []
        reloaded_events: list[list[str]] = []
        manager.on_plugin_loaded(loaded_events.append)
        manager.on_plugins_reloaded(reloaded_events.append)

        # Reload existing target_plugin -> v2.
        _write_plugin_files(
            home,
            "target_plugin",
            """
VERSION = "v2"
def _target_hook(**kwargs):
    return {"target": VERSION}
def register(ctx):
    ctx.register_hook("post_llm_call", _target_hook)
""",
        )
        summary = load_and_go_live("target_plugin")
        assert summary is not None and summary["key"] == "target_plugin"
        assert manager._plugins["peer_plugin"].module is peer_mod_before
        assert manager._plugins["target_plugin"].module is not target_mod_before
        assert tracker_file.read_text(encoding="utf-8").splitlines() == ["import"]
        assert manager.invoke_hook("pre_llm_call") == [{"peer": "ok"}]
        assert manager.invoke_hook("post_llm_call") == [{"target": "v2"}]
        assert loaded_events == []
        assert reloaded_events == [["target_plugin"]]

        # Install newcomer_plugin on disk and activate it -> peer_plugin and target_plugin stay untouched.
        target_mod_v2 = manager._plugins["target_plugin"].module
        _write_plugin_files(
            home,
            "newcomer_plugin",
            """
def register(ctx):
    ctx.register_hook("on_session_start", lambda **kw: {"newcomer": True})
""",
        )
        newcomer_summary = load_and_go_live("newcomer_plugin")
        assert newcomer_summary is not None and newcomer_summary["key"] == "newcomer_plugin"
        assert [row["key"] for row in loaded_events[-1]] == ["newcomer_plugin"]
        assert len(reloaded_events) == 1  # unchanged; no existing plugin was reloaded
        assert manager._plugins["peer_plugin"].module is peer_mod_before
        assert manager._plugins["target_plugin"].module is target_mod_v2
        assert tracker_file.read_text(encoding="utf-8").splitlines() == ["import"]
    finally:
        _reset_plugin_managers_for_tests()


def test_targeted_reload_cleans_platform_handlers_and_event_subscriptions_without_duplicates(
    tmp_path, monkeypatch
):
    """Reloading a plugin via `load_and_go_live` removes its prior platform handler factories and
    event-bus subscriptions before re-registering, producing zero duplicates."""
    from hermes_cli.plugins import get_plugin_manager
    from hermes_cli.plugins_activation import load_and_go_live

    _reset_plugin_managers_for_tests()
    home = _configure_isolated_home(
        tmp_path,
        monkeypatch,
        enabled=["emitter_plugin", "subscriber_plugin"],
    )
    events_log = tmp_path / "sub_events.log"
    _write_plugin_files(
        home,
        "emitter_plugin",
        """
CTX = None
def register(ctx):
    global CTX
    CTX = ctx
""",
    )

    def _subscriber_source(tag: str) -> str:
        return f"""
from pathlib import Path

TAG = {tag!r}
LOG = Path({str(events_log)!r})

def _factory(native, adapter):
    return TAG

def _on_ping(**payload):
    prev = LOG.read_text(encoding="utf-8") if LOG.exists() else ""
    LOG.write_text(prev + f"{{TAG}}:{{payload.get('seq')}}\\n", encoding="utf-8")

def register(ctx):
    ctx.register_platform_handler("telegram", _factory)
    ctx.subscribe("emitter_plugin:ping", _on_ping)
"""

    _write_plugin_files(home, "subscriber_plugin", _subscriber_source("v1"))

    manager = get_plugin_manager()
    try:
        manager.discover_and_load()
        assert len(manager.get_platform_handler_factories("telegram")) == 1
        assert len(manager.snapshot_platform_handler_factories("telegram")) == 1
        assert manager.get_platform_handler_factories("telegram")[0][0](None, None) == "v1"

        emitter_ctx = manager._plugins["emitter_plugin"].module.CTX
        assert emitter_ctx.emit("ping", {"seq": 1}) == 1
        assert manager._wait_for_event_dispatch(timeout=2.0)
        assert events_log.read_text(encoding="utf-8").splitlines() == ["v1:1"]

        # Targeted reload of subscriber_plugin -> v2.
        _write_plugin_files(home, "subscriber_plugin", _subscriber_source("v2"))
        load_and_go_live("subscriber_plugin")

        factories = manager.get_platform_handler_factories("telegram")
        snap = manager.snapshot_platform_handler_factories("telegram")
        assert len(factories) == 1
        assert len(snap) == 1
        assert factories[0][0](None, None) == "v2"
        assert snap[0][2] is manager._plugins["subscriber_plugin"].module

        assert emitter_ctx.emit("ping", {"seq": 2}) == 1
        assert manager._wait_for_event_dispatch(timeout=2.0)
        assert events_log.read_text(encoding="utf-8").splitlines() == ["v1:1", "v2:2"]
    finally:
        _reset_plugin_managers_for_tests()


def test_targeted_disable_and_remove_unload_only_target_plugin(tmp_path, monkeypatch):
    """Disabling or removing a plugin and running `load_and_go_live` detaches only that plugin's
    registrations, platform handlers, subscriptions, and `on_unload`, leaving peers active."""
    import shutil
    from hermes_cli.plugins import get_plugin_manager
    from hermes_cli.plugins_activation import load_and_go_live
    from tools.registry import registry

    _reset_plugin_managers_for_tests()
    home = _configure_isolated_home(
        tmp_path,
        monkeypatch,
        enabled=["peer_plugin", "disabling_plugin", "removing_plugin"],
    )
    unload_log = tmp_path / "unloads.log"
    _write_plugin_files(
        home,
        "peer_plugin",
        f"""
from pathlib import Path
LOG = Path({str(unload_log)!r})
CTX = None
def register(ctx):
    global CTX
    CTX = ctx
    ctx.register_hook("pre_llm_call", lambda **kw: {{"peer": "still_here"}})
    ctx.on_unload(lambda: LOG.write_text((LOG.read_text(encoding="utf-8") if LOG.exists() else "") + "peer\\n", encoding="utf-8"))
""",
    )
    _write_plugin_files(
        home,
        "disabling_plugin",
        f"""
from pathlib import Path
LOG = Path({str(unload_log)!r})
def register(ctx):
    ctx.register_tool(
        name="disabling_probe_tool",
        toolset="plugin_disabling_probe",
        schema={{"name": "disabling_probe_tool", "parameters": {{"type": "object", "properties": {{}}}}}},
        handler=lambda args, **kw: "ok",
    )
    ctx.register_hook("post_llm_call", lambda **kw: {{"disabling": True}})
    ctx.register_platform_handler("telegram", lambda native, adapter: "disabling")
    ctx.subscribe("peer_plugin:ping", lambda **p: None)
    ctx.on_unload(lambda: LOG.write_text((LOG.read_text(encoding="utf-8") if LOG.exists() else "") + "disabling\\n", encoding="utf-8"))
""",
    )
    _write_plugin_files(
        home,
        "removing_plugin",
        f"""
from pathlib import Path
LOG = Path({str(unload_log)!r})
def register(ctx):
    ctx.register_hook("on_session_start", lambda **kw: {{"removing": True}})
    ctx.on_unload(lambda: LOG.write_text((LOG.read_text(encoding="utf-8") if LOG.exists() else "") + "removing\\n", encoding="utf-8"))
""",
    )

    manager = get_plugin_manager()
    try:
        manager.discover_and_load()
        peer_mod = manager._plugins["peer_plugin"].module
        assert registry.get_entry("disabling_probe_tool") is not None
        assert len(manager.get_platform_handler_factories("telegram")) == 1

        reloaded_events: list[list[str]] = []
        manager.on_plugins_reloaded(reloaded_events.append)

        # 1. Disable `disabling_plugin` in config.yaml and run live activation for it.
        (home / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "plugins": {
                        "enabled": ["peer_plugin", "removing_plugin"],
                        "disabled": ["disabling_plugin"],
                    }
                }
            ),
            encoding="utf-8",
        )
        assert load_and_go_live("disabling_plugin") is None
        assert registry.get_entry("disabling_probe_tool") is None
        assert manager.invoke_hook("post_llm_call") == []
        assert manager.get_platform_handler_factories("telegram") == []
        assert manager.snapshot_platform_handler_factories("telegram") == []
        assert peer_mod.CTX.emit("ping", {}) == 0
        assert manager._plugins["disabling_plugin"].enabled is False
        assert manager._plugins["peer_plugin"].module is peer_mod
        assert manager._plugins["removing_plugin"].enabled is True
        assert unload_log.read_text(encoding="utf-8").splitlines() == ["disabling"]
        assert reloaded_events[-1] == ["disabling_plugin"]

        # 2. Delete `removing_plugin` from disk and run live activation for it.
        shutil.rmtree(home / "plugins" / "removing_plugin")
        assert load_and_go_live("removing_plugin") is None
        assert "removing_plugin" not in manager._plugins
        assert manager.invoke_hook("on_session_start") == []
        assert manager._plugins["peer_plugin"].module is peer_mod
        assert manager.invoke_hook("pre_llm_call") == [{"peer": "still_here"}]
        assert unload_log.read_text(encoding="utf-8").splitlines() == ["disabling", "removing"]
        assert reloaded_events[-1] == ["removing_plugin"]
    finally:
        _reset_plugin_managers_for_tests()


def test_reload_plugin_falls_back_on_reverse_requires_plugins_and_uninitialized_or_safe_mode(
    tmp_path, monkeypatch
):
    """`reload_plugin` delegates to `discover_and_load(force=False)` when uninitialized, honors
    `HERMES_SAFE_MODE`, and falls back to `discover_and_load(force=True)` when another loaded
    plugin declares `requires_plugins` referencing the target."""
    from hermes_cli.plugins import get_plugin_manager
    from hermes_cli.plugins_activation import load_and_go_live

    _reset_plugin_managers_for_tests()
    home = _configure_isolated_home(
        tmp_path,
        monkeypatch,
        enabled=["base_plugin", "dependent_plugin"],
    )
    order_log = tmp_path / "load_order.log"
    _write_plugin_files(
        home,
        "base_plugin",
        f"""
from pathlib import Path
LOG = Path({str(order_log)!r})
TOKEN = "base_v1"
def register(ctx):
    LOG.write_text((LOG.read_text(encoding="utf-8") if LOG.exists() else "") + f"base:{{TOKEN}}\\n", encoding="utf-8")
""",
    )
    _write_plugin_files(
        home,
        "dependent_plugin",
        f"""
from pathlib import Path
import sys
LOG = Path({str(order_log)!r})
def register(ctx):
    base_tok = sys.modules["hermes_plugins.base_plugin"].TOKEN
    LOG.write_text((LOG.read_text(encoding="utf-8") if LOG.exists() else "") + f"dep:{{base_tok}}\\n", encoding="utf-8")
""",
        manifest_extra={"manifest_version": 2, "requires_plugins": [{"id": "base_plugin"}]},
    )

    manager = get_plugin_manager()
    try:
        # 1. Safe-mode guard skips loading even when reload_plugin is called directly.
        monkeypatch.setenv("HERMES_SAFE_MODE", "1")
        manager.reload_plugin("base_plugin")
        assert manager._discovered is True
        assert manager._plugins == {}

        # 2. Uninitialized manager (`_discovered == False`) delegates to initial discovery.
        monkeypatch.delenv("HERMES_SAFE_MODE", raising=False)
        manager._discovered = False
        manager.reload_plugin("base_plugin")
        assert manager._discovered is True
        assert order_log.read_text(encoding="utf-8").splitlines() == ["base:base_v1", "dep:base_v1"]

        # 3. Updating `base_plugin` triggers full topological fallback because `dependent_plugin` requires it.
        _write_plugin_files(
            home,
            "base_plugin",
            f"""
from pathlib import Path
LOG = Path({str(order_log)!r})
TOKEN = "base_v2"
def register(ctx):
    LOG.write_text((LOG.read_text(encoding="utf-8") if LOG.exists() else "") + f"base:{{TOKEN}}\\n", encoding="utf-8")
""",
        )
        load_and_go_live("base_plugin")
        assert order_log.read_text(encoding="utf-8").splitlines() == [
            "base:base_v1",
            "dep:base_v1",
            "base:base_v2",
            "dep:base_v2",
        ]
    finally:
        _reset_plugin_managers_for_tests()
