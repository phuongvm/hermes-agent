"""Hosted dashboard plugin error handling and traceback logging (WS-1b).

Verifies that both ``run_hosted_request`` / ``_mount_hosted_plugin_api`` (launch profile
``plugins.isolation: host``) and ``forward_secondary_plugin_request`` (secondary profile host):
1. Preserve HTTP 504 on ``TimeoutError``.
2. Catch non-timeout ``Exception`` (such as ``PluginHostUnavailable`` or ``RuntimeError``),
   log ``_log.exception(...)`` with ``exc_info`` to ``hermes_cli.web_server`` (never lost to
   uncaptured uvicorn stderr), and return structured HTTP 502 JSON with
   ``{"error": "plugin_host_error", ...}``.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from hermes_cli import web_server_dashboard, web_server_plugin_profiles
from hermes_cli.plugin_host import PluginHost
from hermes_cli.plugin_host_wire import PluginHostUnavailable
from tests.hermes_cli import test_plugin_secondary_profile_host as secondary

daemon = secondary.daemon


def _launch_hosted(daemon):
    secondary._install(daemon.launch, "launch-hosted")
    secondary._plugins(daemon.launch, enabled=["launch-hosted"], isolation="host")
    return "/api/plugins/launch-hosted/ping", lambda: daemon.owner, "launch-hosted"


def _secondary_hosted(daemon):
    secondary._beta_plugin(daemon)
    return secondary.PING, daemon.beta_ticket, secondary.NAME


@pytest.mark.asyncio
async def test_run_hosted_request_preserves_504_on_timeout(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(web_server_plugin_profiles, "HOSTED_REQUEST_TIMEOUT_SECS", 0.05)
    release = asyncio.Event()

    def slow_call(_timeout: float):
        import time as _time

        deadline = _time.monotonic() + 0.3
        while not release.is_set() and _time.monotonic() < deadline:
            _time.sleep(0.01)  # health: allow HX013 -- threadpool worker deliberately outlives 50ms timeout
        return {"status": 200, "headers": [], "body": b"{}"}

    try:
        with caplog.at_level(logging.WARNING, logger="hermes_cli.web_server"):
            response = await web_server_plugin_profiles.run_hosted_request(tmp_path, "radar", slow_call)
    finally:
        release.set()

    assert response.status_code == 504
    payload = json.loads(response.body.decode("utf-8"))
    assert "radar" in payload["detail"]
    assert any("did not answer within" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_run_hosted_request_logs_exception_and_returns_502_json(tmp_path, caplog):
    def failing_call(_timeout: float):
        raise PluginHostUnavailable("child host exited unexpectedly")

    with caplog.at_level(logging.ERROR, logger="hermes_cli.web_server"):
        response = await web_server_plugin_profiles.run_hosted_request(tmp_path, "radar", failing_call)

    assert response.status_code == 502
    payload = json.loads(response.body.decode("utf-8"))
    assert payload["error"] == "plugin_host_error"
    assert payload["plugin"] == "radar"
    assert payload["error_type"] == "PluginHostUnavailable"
    assert "radar" in payload["detail"]

    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR and "radar" in r.getMessage()]
    assert len(error_records) == 1
    assert error_records[0].exc_info is not None
    assert isinstance(error_records[0].exc_info[1], PluginHostUnavailable)


@pytest.mark.parametrize("setup", [_launch_hosted, _secondary_hosted], ids=["launch-mount", "secondary-profile"])
def test_hosted_plugin_route_wraps_host_exception_into_502_with_logged_traceback(
    daemon, monkeypatch, caplog, setup
):
    url, credentials, plugin_name = setup(daemon)

    def boom(host, *args, **kwargs):
        raise PluginHostUnavailable("rpc pipe broken on cold start")

    monkeypatch.setattr(PluginHost, "asgi_request", boom)

    with caplog.at_level(logging.ERROR, logger="hermes_cli.web_server"):
        response = daemon.client.get(url, headers=credentials())

    assert response.status_code == 502
    payload = response.json()
    assert payload["error"] == "plugin_host_error"
    assert payload["plugin"] == plugin_name
    assert payload["error_type"] == "PluginHostUnavailable"
    assert plugin_name in payload["detail"]

    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR and plugin_name in r.getMessage()]
    assert len(error_records) == 1
    assert error_records[0].exc_info is not None
    assert isinstance(error_records[0].exc_info[1], PluginHostUnavailable)


def test_mount_hosted_plugin_api_catches_lookup_exception_into_502_with_traceback(
    daemon, monkeypatch, caplog
):
    url, credentials, plugin_name = _launch_hosted(daemon)
    # Prime route mount first so _mount_hosted_plugin_api registers the route
    monkeypatch.setattr(
        PluginHost,
        "asgi_request",
        lambda host, *a, **kw: {"status": 200, "headers": [], "body": b'{"ok": true}'},
    )
    assert daemon.client.get(url, headers=credentials()).status_code == 200

    def broken_lookup(_name: str):
        raise RuntimeError("transient host lookup failure")

    monkeypatch.setattr(web_server_dashboard, "_hosted_plugin_for_request", broken_lookup)

    with caplog.at_level(logging.ERROR, logger="hermes_cli.web_server"):
        response = daemon.client.get(url, headers=credentials())

    assert response.status_code == 502
    payload = response.json()
    assert payload["error"] == "plugin_host_error"
    assert payload["plugin"] == plugin_name
    assert payload["error_type"] == "RuntimeError"
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR and plugin_name in r.getMessage()]
    assert len(error_records) == 1
    assert error_records[0].exc_info is not None
