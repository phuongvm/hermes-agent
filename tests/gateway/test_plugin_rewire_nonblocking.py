"""Regression tests for G-05a: snapshot_platform_factories and gateway event-loop
rewiring must never block on PluginManager._discovery_lock while a background thread
is importing a slow plugin module (preventing the 90s watchdog exit-75 deadlock),
while preserving #166360 owner-module consistency and mid-reload handler continuity.
"""

from __future__ import annotations

import asyncio
import os
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.run_plugin_rewire import GatewayPluginRewireMixin, snapshot_platform_factories
from hermes_cli.plugins import discover_plugins, get_plugin_manager
from plugins.platforms.telegram.adapter import TelegramAdapter


class _PtbApp:
    def __init__(self):
        self.handlers: dict = {}

    def add_handler(self, handler, group: int = 0):
        if group not in self.handlers:
            self.handlers[group] = []
            self.handlers = dict(sorted(self.handlers.items()))
        self.handlers[group].append(handler)


def _write_fast_telegram_plugin(home: Path, name: str = "fast_tg", tag: str = "v1") -> None:
    d = home / "plugins" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {name}\nversion: '0.1'\ndescription: fast telegram handler\n",
        encoding="utf-8",
    )
    (d / "__init__.py").write_text(
        textwrap.dedent(
            f"""
            TAG = {tag!r}
            CALLS = 0
            def _handler():
                return (TAG, globals())
            def _wire(app, _adapter):
                global CALLS
                CALLS += 1
                if hasattr(app, "add_handler"):
                    app.add_handler(_handler)
            def register(ctx):
                ctx.register_platform_handler("telegram", _wire)
            """
        ),
        encoding="utf-8",
    )


def _write_slow_import_plugin(home: Path, gate_mod_name: str, name: str = "zz_slow_import") -> None:
    d = home / "plugins" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {name}\nversion: '0.1'\ndescription: slow import simulation\n",
        encoding="utf-8",
    )
    (d / "__init__.py").write_text(
        textwrap.dedent(
            f"""
            import sys
            gate = sys.modules[{gate_mod_name!r}]
            gate.ENTERED.set()
            gate.RELEASE.wait(timeout=5.0)
            def register(ctx):
                pass
            """
        ),
        encoding="utf-8",
    )


def test_event_loop_rewire_and_snapshot_never_block_on_slow_plugin_import(monkeypatch):
    """While a background thread holds _discovery_lock inside exec_module for a slow
    plugin during force-reload:
    1. The asyncio event loop calling snapshot_platform_factories / rewire_plugin_handlers
       returns immediately (< 0.25s) instead of stalling on _discovery_lock.
    2. Already-wired v1 handlers remain intact mid-reload (not prematurely torn down).
    3. Once the slow import releases and discovery finishes, the scheduled loop rewire
       cleanly retires v1 and wires v2 with its exact owning module.
    """
    import types

    home = Path(os.environ["HERMES_HOME"])
    gate_mod_name = "_test_g05a_slow_plugin_gate"
    gate_mod = types.ModuleType(gate_mod_name)
    gate_mod.ENTERED = threading.Event()
    gate_mod.RELEASE = threading.Event()
    monkeypatch.setitem(sys.modules, gate_mod_name, gate_mod)

    _write_fast_telegram_plugin(home, tag="v1")
    (home / "config.yaml").write_text(
        "plugins:\n  isolation: in_process\n  enabled: [fast_tg]\n",
        encoding="utf-8",
    )
    discover_plugins(force=True)
    manager = get_plugin_manager()
    mod_v1 = sys.modules["hermes_plugins.fast_tg"]

    app = _PtbApp()
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="t", extra={}))
    adapter._wire_plugin_handlers(app)
    assert len(app.handlers[0]) == 1
    assert app.handlers[0][0]()[0] == "v1"
    assert mod_v1.CALLS == 1

    # Now enable a slow-importing plugin alongside updated v2 of fast_tg.
    _write_fast_telegram_plugin(home, tag="v2")
    _write_slow_import_plugin(home, gate_mod_name)
    (home / "config.yaml").write_text(
        "plugins:\n  isolation: in_process\n  enabled: [fast_tg, zz_slow_import]\n",
        encoding="utf-8",
    )

    class _Runner(GatewayPluginRewireMixin):
        adapters = {Platform.TELEGRAM: adapter}

        def _schedule_platform_reconcile(self, *args, **kwargs):
            pass

    async def _scenario() -> float:
        runner = _Runner()
        runner._subscribe_plugin_rewire(manager)
        runner._rewire_plugin_handlers()  # warm running-gateway state before mid-run reload

        reload_task = asyncio.create_task(asyncio.to_thread(manager.discover_and_load, True))
        try:
            # Wait for background discovery thread to hold _discovery_lock inside exec_module.
            entered = await asyncio.to_thread(gate_mod.ENTERED.wait, 3.0)
            assert entered, "Background discovery never reached slow plugin exec_module"

            # Measure event-loop responsiveness while _discovery_lock is held by background thread!
            t0 = time.perf_counter()
            snap = snapshot_platform_factories(manager, "telegram")
            runner._rewire_plugin_handlers()
            elapsed = time.perf_counter() - t0

            # Mid-reload: must not block on _discovery_lock (which is held for up to 5s) AND must keep v1 live.
            assert elapsed < 0.25, f"Event-loop rewire stalled for {elapsed:.3f}s while _discovery_lock held"
            assert len(snap) == 1 and snap[0][1] == "fast_tg" and snap[0][2] is mod_v1
            assert len(app.handlers[0]) == 1 and app.handlers[0][0]()[0] == "v1"
        finally:
            gate_mod.RELEASE.set()
            await reload_task

        # Allow call_soon_threadsafe rewire callbacks scheduled after discovery to run on the loop.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return elapsed

    asyncio.run(_scenario())

    mod_v2 = sys.modules["hermes_plugins.fast_tg"]
    assert mod_v2 is not mod_v1
    assert mod_v2.CALLS == 1
    assert len(app.handlers[0]) == 1
    assert app.handlers[0][0]() == ("v2", mod_v2.__dict__)


def test_failed_plugin_rolls_back_platform_handler_from_published_snapshot():
    """If a plugin registers a platform handler and then raises in register(ctx), its
    factory must not leak into either get_platform_handler_factories or
    snapshot_platform_factories, and standalone unload() clears the published snapshot."""
    home = Path(os.environ["HERMES_HOME"])
    _write_fast_telegram_plugin(home, tag="good")
    broken_dir = home / "plugins" / "broken_tg"
    broken_dir.mkdir(parents=True, exist_ok=True)
    (broken_dir / "plugin.yaml").write_text(
        "name: broken_tg\nversion: '0.1'\ndescription: fails mid-register\n",
        encoding="utf-8",
    )
    (broken_dir / "__init__.py").write_text(
        textwrap.dedent(
            """
            def register(ctx):
                ctx.register_platform_handler("telegram", lambda app, adapter: None)
                raise RuntimeError("boom after registering platform handler")
            """
        ),
        encoding="utf-8",
    )
    (home / "config.yaml").write_text(
        "plugins:\n  isolation: in_process\n  enabled: [fast_tg, broken_tg]\n",
        encoding="utf-8",
    )

    discover_plugins(force=True)
    manager = get_plugin_manager()
    snap = snapshot_platform_factories(manager, "telegram")
    assert [name for _factory, name, _mod in snap] == ["fast_tg"]
    assert [name for _factory, name in manager.get_platform_handler_factories("telegram")] == ["fast_tg"]

    manager.unload()
    assert snapshot_platform_factories(manager, "telegram") == []

