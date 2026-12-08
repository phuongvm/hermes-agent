"""``GET /api/health`` ``commit`` contract (review G4).

The public health probe reports the backend's BOOT ``commit`` so an attaching client can refuse a
backend whose boot commit differs from its checkout: a ``serve`` that outlived ``hermes update``
is never re-adopted. The field must always be present
(``null`` off git) and must come from ``get_version_info().commit``.
"""

from __future__ import annotations

import pytest

from hermes_cli.version_info import VersionInfo


def _info(commit: str | None) -> VersionInfo:
    return VersionInfo(base_version="2026.10.1", derived_version="2026.10.1", distance=0,
                       commit=commit, branch="main", source="git")


@pytest.mark.parametrize("commit", ["0fbe50a9d88aa7e1c0b5f3d2e4a6b8c9d0e1f2a3", None])
def test_health_reports_the_boot_commit_from_version_info(monkeypatch, commit):
    from starlette.testclient import TestClient

    from hermes_cli.web_routers import status
    import hermes_cli.web_server as ws

    monkeypatch.setattr(status, "get_version_info", lambda: _info(commit))

    response = TestClient(ws.app).get("/api/health")  # public: no session token

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert "commit" in body, "attaching clients key the boot-identity decision on this field"
    assert body["commit"] == commit


def test_retirement_fence_snapshot_and_is_committed_lifecycle(monkeypatch):
    from dataclasses import FrozenInstanceError

    from hermes_cli import web_server_idle_proof
    from hermes_cli.backend_retirement import LifecycleSnapshot, RetirementFence

    fence = RetirementFence()
    now = [100.0]
    monkeypatch.setattr(fence, "_now", lambda: now[0], raising=False)

    initial = fence.snapshot()
    assert initial == LifecycleSnapshot(
        preparing=False,
        committed=False,
        active_work=0,
        has_permit=False,
        draining=False,
        admission_open=True,
    )
    assert fence.is_committed() is False
    with pytest.raises(FrozenInstanceError):
        initial.draining = True  # type: ignore[misc]

    with fence.work() as admitted:
        assert admitted is True
        active_snap = fence.snapshot()
        assert active_snap.active_work == 1
        assert active_snap.draining is False
        assert active_snap.admission_open is True

    observed_during_prepare: list[tuple[LifecycleSnapshot, bool]] = []

    def _busy_probe():
        observed_during_prepare.append((fence.snapshot(), fence.acquire()))
        return {"idle": False}

    monkeypatch.setattr(web_server_idle_proof, "idle_proof", _busy_probe)
    assert fence.prepare() == {"ok": False, "idle": False}
    assert len(observed_during_prepare) == 1
    prep_snap, acquired_while_preparing = observed_during_prepare[0]
    assert acquired_while_preparing is False
    assert prep_snap.preparing is True
    assert prep_snap.draining is True
    assert prep_snap.admission_open is False
    assert fence.snapshot().draining is False

    monkeypatch.setattr(web_server_idle_proof, "idle_proof", lambda: {"idle": True})
    permit_1 = fence.prepare()
    assert permit_1["ok"] is True
    permitted_snap = fence.snapshot()
    assert permitted_snap.has_permit is True
    assert permitted_snap.draining is True
    assert permitted_snap.admission_open is False
    assert fence.is_committed() is False

    assert fence.cancel(permit_1["token"]) == {"ok": True}
    cancelled_snap = fence.snapshot()
    assert cancelled_snap.has_permit is False
    assert cancelled_snap.draining is False
    assert cancelled_snap.admission_open is True

    permit_2 = fence.prepare()
    assert permit_2["ok"] is True
    now[0] += 30.0
    expired_snap = fence.snapshot()
    assert expired_snap.has_permit is False
    assert expired_snap.draining is False
    assert expired_snap.admission_open is True

    permit_3 = fence.prepare()
    assert permit_3["ok"] is True
    assert fence.commit(permit_3["token"]) == {"ok": True}
    assert fence.is_committed() is True
    now[0] += 3600.0
    committed_snap = fence.snapshot()
    assert committed_snap.committed is True
    assert committed_snap.has_permit is True
    assert committed_snap.draining is True
    assert committed_snap.admission_open is False


def test_health_enriches_disk_commit_code_skew_and_draining(monkeypatch):
    from starlette.testclient import TestClient

    from gateway import code_skew
    from hermes_cli import backend_retirement, web_server_idle_proof
    from hermes_cli.web_routers import status
    import hermes_cli.web_server as ws

    fence = backend_retirement.RetirementFence()
    monkeypatch.setattr(backend_retirement, "retirement", fence)
    monkeypatch.setattr(web_server_idle_proof, "idle_proof", lambda: {"idle": True})

    boot_sha = "7ccfa2f506111111111111111111111111111111"
    disk_sha = "d6f16caee91723f7337d1093ac4425fbf5cd5e35"
    monkeypatch.setattr(status, "get_version_info", lambda: _info(boot_sha))
    monkeypatch.setattr(code_skew, "current_code_sha", lambda: boot_sha)
    monkeypatch.setattr(code_skew, "detect_code_skew", lambda: None)

    client = TestClient(ws.app)
    clean_body = client.get("/api/health").json()
    for key in ("ok", "version", "displayVersion", "commit", "auth_required",
                "disk_commit", "code_skew", "draining"):
        assert key in clean_body
    assert clean_body["commit"] == boot_sha
    assert clean_body["disk_commit"] == boot_sha
    assert clean_body["code_skew"] is False
    assert clean_body["draining"] is False

    monkeypatch.setattr(code_skew, "current_code_sha", lambda: disk_sha)
    monkeypatch.setattr(code_skew, "detect_code_skew", lambda: ("7ccfa2f506", "d6f16caee9"))
    permit = fence.prepare()
    assert permit["ok"] is True

    skew_body = client.get("/api/health").json()
    assert skew_body["disk_commit"] == disk_sha
    assert skew_body["code_skew"] is True
    assert skew_body["draining"] is True

    # Non-git install (commit is None) always reports disk_commit=None and code_skew=False.
    monkeypatch.setattr(status, "get_version_info", lambda: _info(None))
    nongit_body = client.get("/api/health").json()
    assert nongit_body["commit"] is None
    assert nongit_body["disk_commit"] is None
    assert nongit_body["code_skew"] is False
    assert nongit_body["draining"] is True


@pytest.mark.parametrize(
    ("supervised_env", "desktop_owned", "ssh_clients", "expected_exit_code"),
    [
        ("1", False, None, 75),
        (None, False, None, None),
        ("0", False, None, None),
        ("1", True, None, None),
        ("1", False, set(), None),
    ],
)
def test_post_health_retirement_commit_signals_uvicorn_and_supervised_exit_75(
    monkeypatch, supervised_env, desktop_owned, ssh_clients, expected_exit_code
):
    from starlette.testclient import TestClient

    from hermes_cli import backend_retirement, web_server_idle_proof
    import hermes_cli.web_server as ws

    class _DummyServer:
        should_exit = False

    fence = backend_retirement.RetirementFence()
    dummy_server = _DummyServer()
    monkeypatch.setattr(backend_retirement, "retirement", fence)
    monkeypatch.setattr(web_server_idle_proof, "idle_proof", lambda: {"idle": True})
    monkeypatch.setattr(ws, "_SESSION_TOKEN", "retirement-status-token")
    monkeypatch.setattr(ws, "is_desktop_owned_backend", lambda: desktop_owned)
    monkeypatch.setattr(ws.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(ws.app.state, "gateway_runner", None, raising=False)
    monkeypatch.setattr(ws.app.state, "ssh_isolated_clients", ssh_clients, raising=False)
    monkeypatch.setattr(ws.app.state, "uvicorn_server", dummy_server, raising=False)
    monkeypatch.setattr(ws.app.state, "exit_code", None, raising=False)
    if supervised_env is None:
        monkeypatch.delenv("HERMES_DASHBOARD_SUPERVISED", raising=False)
    else:
        monkeypatch.setenv("HERMES_DASHBOARD_SUPERVISED", supervised_env)

    client = TestClient(ws.app)
    headers = {"X-Hermes-Session-Token": "retirement-status-token"}

    prepared = client.post("/api/health/retirement", json={"action": "prepare"}, headers=headers)
    assert prepared.status_code == 200
    token = prepared.json()["token"]

    rejected = client.post(
        "/api/health/retirement",
        json={"action": "commit", "token": "wrong-permit-token"},
        headers=headers,
    )
    assert rejected.status_code == 200
    assert rejected.json() == {"ok": False}
    assert dummy_server.should_exit is False
    assert ws.app.state.exit_code is None

    committed = client.post(
        "/api/health/retirement",
        json={"action": "commit", "token": token},
        headers=headers,
    )
    assert committed.status_code == 200
    assert committed.json() == {"ok": True}
    assert dummy_server.should_exit is True
    assert ws.app.state.exit_code == expected_exit_code


def test_start_server_runtime_binds_and_cleans_up_uvicorn_server_on_app_state(monkeypatch):
    from hermes_cli import isolated_scope, resource_limits
    import hermes_cli.nous_auth_keepalive as keepalive
    import hermes_cli.update_proxy_env as proxy_env
    import hermes_cli.web_server as ws
    import tui_gateway.launch_profile_policy as launch_policy
    import tui_gateway.server as tui_server

    sentinel_server = object()
    sentinel_config = object()
    observed: dict[str, object] = {}

    monkeypatch.setattr(proxy_env, "restore_user_proxy_env", lambda: None)
    monkeypatch.setattr(resource_limits, "apply_nofile_soft_limit", lambda: None)
    monkeypatch.setattr(keepalive, "start_nous_auth_keepalive", lambda: None)
    monkeypatch.setattr(ws, "_configure_auth_gate", lambda *a, **kw: None)
    monkeypatch.setattr(isolated_scope, "record_launch_scope", lambda **kw: None)
    monkeypatch.setattr(ws, "_build_uvicorn_server", lambda *a, **kw: (sentinel_config, sentinel_server))
    monkeypatch.setattr(tui_server, "install_exit_flush_signal_handlers", lambda: None)
    monkeypatch.setattr(ws, "_port_bind_conflict", lambda *a, **kw: False)
    monkeypatch.setattr(launch_policy, "activate_multi_profile_hosting_eagerly", lambda: None)

    ws.app.state.exit_code = 99

    def _fake_run_serve(serve_fn, config, host, port, *, headless=None):
        observed["uvicorn_server"] = getattr(ws.app.state, "uvicorn_server", None)
        observed["exit_code"] = getattr(ws.app.state, "exit_code", "unset")

    monkeypatch.setattr(ws, "_run_serve", _fake_run_serve)
    ws._start_server_runtime(host="127.0.0.1", port=0, open_browser=False)

    assert observed["uvicorn_server"] is sentinel_server
    assert observed["exit_code"] is None
    assert getattr(ws.app.state, "uvicorn_server", None) is None
    assert getattr(ws.app.state, "exit_code", None) is None
