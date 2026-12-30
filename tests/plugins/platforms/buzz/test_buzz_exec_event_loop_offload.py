"""Regression: Buzz CLI plumbing never runs its blocking env/credential work on the event loop.

Production stall (gateway agent.log, 6.9s): ``_ws_discovery_loop -> _rediscover_and_subscribe -> _discover_dms
-> _run_cli -> _exec_buzz -> hermes_subprocess_env``. Building the sanitized child environment and resolving the
Buzz credentials (scoped secrets + credentials JSON on disk) are synchronous, so both must run through
``asyncio.to_thread``, which also carries the caller's ContextVars (the multiplex secret scope) into the worker.
"""

from __future__ import annotations

import contextvars
import threading

import pytest

import terminal_backends.local as local_backend
from gateway.config import PlatformConfig
from plugins.platforms.buzz import adapter as buzz_adapter

_PROBE: contextvars.ContextVar[str] = contextvars.ContextVar("buzz_offload_probe", default="unset")


class _FakeProc:
    returncode = 0

    async def communicate(self, _stdin=None):
        return b"[]", b""

    def kill(self):
        pass

    async def wait(self):
        return 0


@pytest.mark.asyncio
async def test_exec_buzz_builds_child_env_off_the_event_loop(monkeypatch):
    loop_thread = threading.get_ident()
    seen: dict = {}

    def recording_env(**_kwargs):
        seen["thread"] = threading.get_ident()
        seen["probe"] = _PROBE.get()
        return {"HERMES_REAL_HOME": "/home/operator", "BUZZ_AUTH_TAG": "stale"}

    spawned: dict = {}

    async def fake_create_subprocess_exec(*argv, **kwargs):
        spawned["argv"] = argv
        spawned["env"] = kwargs["env"]
        return _FakeProc()

    monkeypatch.setattr(local_backend, "hermes_subprocess_env", recording_env)
    monkeypatch.setattr(buzz_adapter.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    _PROBE.set("caller-scope")

    rc, out, err = await buzz_adapter._exec_buzz(
        "/fake/buzz", ["users", "get"], relay_url="wss://relay.example", private_key="k" * 16,
    )

    assert (rc, out, err) == (0, "[]", "")
    assert seen["thread"] != loop_thread, "hermes_subprocess_env() ran on the event-loop thread"
    assert seen["probe"] == "caller-scope", "ContextVars were not carried into the env build"
    env = spawned["env"]
    assert spawned["argv"] == ("/fake/buzz", "users", "get")
    assert env["HOME"] == "/home/operator"
    assert env["BUZZ_RELAY_URL"] == "wss://relay.example"
    assert env["BUZZ_PRIVATE_KEY"] == "k" * 16
    assert "BUZZ_AUTH_TAG" not in env  # stale inherited tag dropped when none is configured


@pytest.mark.asyncio
async def test_run_cli_resolves_credentials_off_the_event_loop(monkeypatch):
    loop_thread = threading.get_ident()
    seen: dict = {}

    def recording_key(extra=None):
        seen["private_key"] = (threading.get_ident(), _PROBE.get(), extra)
        return "nsec1resolved"

    def recording_tag(extra=None):
        seen["auth_tag"] = (threading.get_ident(), _PROBE.get(), extra)
        return '["auth","tag"]'

    exec_calls: list = []

    async def fake_exec(cli_path, args, **kwargs):
        exec_calls.append((cli_path, list(args), kwargs))
        return 0, "[]", ""

    adapter = buzz_adapter.BuzzAdapter(PlatformConfig(enabled=True, extra={"relay_url": "wss://relay.example"}))
    adapter.cli_path = "/fake/buzz"
    adapter._private_key = adapter._auth_tag = ""
    monkeypatch.setattr(buzz_adapter, "_resolve_private_key", recording_key)
    monkeypatch.setattr(buzz_adapter, "_resolve_auth_tag", recording_tag)
    monkeypatch.setattr(buzz_adapter, "_exec_buzz", fake_exec)
    _PROBE.set("caller-scope")

    assert await adapter._run_cli(["dms", "list"]) == (0, "[]", "")

    for name in ("private_key", "auth_tag"):
        thread, probe, extra = seen[name]
        assert thread != loop_thread, f"_resolve_{name} ran on the event-loop thread"
        assert probe == "caller-scope"
        assert extra is adapter._extra
    assert (adapter._private_key, adapter._auth_tag) == ("nsec1resolved", '["auth","tag"]')
    assert exec_calls == [("/fake/buzz", ["dms", "list"], {
        "relay_url": adapter.relay_url, "private_key": "nsec1resolved", "auth_tag": '["auth","tag"]', "input_text": None,
    })]

    # Resolved once: later calls reuse the cached credentials without another resolution.
    seen.clear()
    assert await adapter._run_cli(["channels", "list"]) == (0, "[]", "")
    assert seen == {}
