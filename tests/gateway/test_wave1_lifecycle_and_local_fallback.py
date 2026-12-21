"""Regression tests for Windows plugin host CREATE_NEW_PROCESS_GROUP and --replace clean lifecycle sentinel."""

from __future__ import annotations

import io
import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import status as gateway_status
from gateway.lifecycle_ledger import get_lifecycle_sentinel_path, record_startup
from hermes_cli import plugin_host as plugin_host_mod
from hermes_cli.plugin_host import PluginHost

_WINDOWS_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
_DEAD_PID = 2**22 + 54321


def test_plugin_host_ensure_started_adds_create_new_process_group_on_windows(tmp_path: Path, monkeypatch) -> None:
    """On Windows, PluginHost spawns child hosts with CREATE_NEW_PROCESS_GROUP bitwise-OR'd into creationflags."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    captured_kwargs: dict = {}

    class _FakeProc:
        pid = 77777

        def __init__(self) -> None:
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO()
            self.stderr = io.BytesIO()

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    class _FakeChannel:
        closed_reason = None

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self):
            return self

        def call(self, method: str, _params: dict, **_kwargs):
            if method == "hello":
                return {"protocol": 1, "pid": 77777, "python": "3.12"}
            return {}

        def close(self, _reason: str) -> None:
            self.closed_reason = _reason

    def fake_popen(_argv, **kwargs):
        captured_kwargs.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(plugin_host_mod.os, "name", "nt")
    monkeypatch.setattr(plugin_host_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(plugin_host_mod, "Channel", _FakeChannel)
    monkeypatch.setattr("hermes_cli.plugin_isolation.home_moved_refusal", lambda _h: None)
    monkeypatch.setattr("hermes_cli.plugin_isolation.is_launch_home", lambda _h: True)

    manager = SimpleNamespace(owner_home=tmp_path, _plugins={})
    host = PluginHost(manager)
    monkeypatch.setattr(host, "_launcher", lambda _own: ([], None))
    monkeypatch.setattr(host, "_env", lambda *_a, **_kw: {"PATH": ""})

    try:
        host.ensure_started()
    finally:
        host.shutdown()

    flags = captured_kwargs.get("creationflags", 0)
    assert flags & _WINDOWS_CREATE_NEW_PROCESS_GROUP == _WINDOWS_CREATE_NEW_PROCESS_GROUP


def test_plugin_host_popen_kwargs_bitwise_or_and_posix_omission(monkeypatch) -> None:
    """_plugin_host_popen_kwargs bitwise-ORs CREATE_NEW_PROCESS_GROUP on Windows and omits it on POSIX."""
    monkeypatch.setattr(plugin_host_mod.os, "name", "nt")
    win_kwargs = plugin_host_mod._plugin_host_popen_kwargs({"A": "1"}, "/tmp", creationflags=0x08000000)
    assert win_kwargs["creationflags"] == (0x08000000 | _WINDOWS_CREATE_NEW_PROCESS_GROUP)

    monkeypatch.setattr(plugin_host_mod.os, "name", "posix")
    posix_kwargs = plugin_host_mod._plugin_host_popen_kwargs({"A": "1"}, "/tmp")
    assert "creationflags" not in posix_kwargs


def test_replace_takeover_records_clean_replace_before_startup_when_target_force_killed(
    tmp_path: Path, monkeypatch
) -> None:
    """When --replace terminates a target without its Python exit hook running (Windows TerminateProcess/taskkill),
    clearing the takeover marker records exit_reason='clean_replace' so record_startup logs zero unclean exits."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    sentinel_path = get_lifecycle_sentinel_path(tmp_path)
    sentinel_path.parent.mkdir(parents=True, exist_ok=True)
    sentinel_path.write_text(
        json.dumps(
            {
                "phase": "running",
                "pid": _DEAD_PID,
                "start_time": 1000.0,
                "create_time": 998.5,
                "started_at": "2026-12-20T14:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    assert gateway_status.write_takeover_marker(_DEAD_PID, target_home=tmp_path, target_start_time=99850)
    # Target is now dead (terminated by Windows SIGTERM/TerminateProcess or taskkill /T /F).
    monkeypatch.setattr(gateway_status, "_pid_exists", lambda pid: False)
    gateway_status.clear_takeover_marker(tmp_path)

    exited = json.loads(sentinel_path.read_text(encoding="utf-8"))
    assert exited["phase"] == "exited"
    assert exited["pid"] == _DEAD_PID
    assert exited["exit_reason"] == "clean_replace"
    assert exited["create_time"] == 998.5

    # Next boot's record_startup sees a clean replace, NOT an unclean crash.
    assert record_startup(home=tmp_path) is None
    diag_log = tmp_path / "logs" / "gateway-exit-diag.log"
    assert not diag_log.exists()


def test_replace_takeover_leaves_running_sentinel_untouched_when_target_still_alive(
    tmp_path: Path, monkeypatch
) -> None:
    """If --replace fails (e.g. PermissionError) and the target gateway stays alive, its running sentinel is preserved."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    sentinel_path = get_lifecycle_sentinel_path(tmp_path)
    sentinel_path.parent.mkdir(parents=True, exist_ok=True)
    sentinel_path.write_text(
        json.dumps({"phase": "running", "pid": 4242, "start_time": 1000.0, "create_time": 998.5}),
        encoding="utf-8",
    )

    assert gateway_status.write_takeover_marker(4242, target_home=tmp_path, target_start_time=99850)
    monkeypatch.setattr(gateway_status, "_pid_exists", lambda pid: pid == 4242)
    monkeypatch.setattr(gateway_status, "_get_process_start_time", lambda pid: 99850)
    gateway_status.clear_takeover_marker(tmp_path)

    still_running = json.loads(sentinel_path.read_text(encoding="utf-8"))
    assert still_running["phase"] == "running"
    assert still_running["pid"] == 4242


@pytest.mark.asyncio
async def test_send_document_fallback_logs_info_for_local_and_warning_for_external(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """[Local] (and adapters declaring HAS_NATIVE_MEDIA_TRANSPORT=False) log media fallback at INFO;
    external messaging platforms retain WARNING."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from gateway.session_local import LocalSessionAdapter

    class _StubExternalAdapter(BasePlatformAdapter):
        def __init__(self, platform: Platform) -> None:
            super().__init__(PlatformConfig(enabled=True), platform)

        async def connect(self, *, is_reconnect: bool = False) -> bool:
            return True

        async def disconnect(self) -> None:
            pass

        async def send(self, chat_id: str, content: str, reply_to=None, metadata=None) -> SendResult:
            return SendResult(success=True, message_id="m1")

        async def get_chat_info(self, chat_id: str) -> dict:
            return {"id": chat_id, "type": "dm"}

    class _NoTransportAdapter(_StubExternalAdapter):
        HAS_NATIVE_MEDIA_TRANSPORT = False

    local_adapter = LocalSessionAdapter(SimpleNamespace(runner=None, sessions={}))
    no_transport = _NoTransportAdapter(Platform.WEBHOOK)
    external_adapter = _StubExternalAdapter(Platform.SLACK)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="gateway.platforms.base"):
        await local_adapter.send_document("chat-local", "/tmp/exploration.md", file_name="exploration.md")
        await no_transport.send_document("chat-hook", "/tmp/exploration.md", file_name="exploration.md")

    local_records = [r for r in caplog.records if "send_document fallback" in r.getMessage()]
    assert len(local_records) == 2
    assert all(r.levelno == logging.INFO for r in local_records)
    assert "[Local] send_document fallback" in local_records[0].getMessage()

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="gateway.platforms.base"):
        await external_adapter.send_document("C123", "/tmp/exploration.md", file_name="exploration.md")

    ext_records = [r for r in caplog.records if "send_document fallback" in r.getMessage()]
    assert len(ext_records) == 1
    assert ext_records[0].levelno == logging.WARNING
    assert "[Slack] send_document fallback" in ext_records[0].getMessage()

