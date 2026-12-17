"""W0.2: ``/api/status`` exposes secret-source health as ``components.secrets`` (names never public)."""

from __future__ import annotations

import json

import pytest

from hermes_cli import secret_source_health


@pytest.fixture
def client(monkeypatch, _isolate_hermes_home):
    try:
        from starlette.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi/starlette not installed")
    import hermes_cli.web_server as ws
    from hermes_cli.web_routers import status as status_router

    secret_source_health.forget()
    status_router._reset_status_snapshot_cache()
    monkeypatch.setattr(ws, "DASHBOARD_HEALTH", ws.DashboardHealth())
    c = TestClient(ws.app, raise_server_exceptions=False)
    c.headers[ws._SESSION_HEADER_NAME] = ws._SESSION_TOKEN
    yield c
    secret_source_health.forget()
    status_router._reset_status_snapshot_cache()


def test_status_omits_secrets_component_when_no_source_ran(client):
    resp = client.get("/api/status")
    assert resp.status_code == 200
    assert "secrets" not in resp.json()["components"]


def test_degraded_secret_sources_surface_as_component_without_var_names(client):
    from hermes_constants import get_hermes_home

    secret_source_health.record_pass(
        get_hermes_home(), failed={"vaultwarden": "auth_failed"},
        missing={"HONCHO_API_KEY", "GRAPHIFY_API_KEY"}, preserved=1,
    )
    resp = client.get("/api/status")
    body = resp.json()
    secrets = body["components"]["secrets"]
    assert secrets["status"] == "degraded"
    assert secrets["failed_sources"] == ["vaultwarden"]
    assert (secrets["preserved_count"], secrets["missing_count"]) == (1, 2)
    assert body["overall"] == "degraded"
    payload = json.dumps(body)
    assert "HONCHO_API_KEY" not in payload and "GRAPHIFY_API_KEY" not in payload


def test_healthy_secret_sources_report_ok(client):
    from hermes_constants import get_hermes_home

    secret_source_health.record_pass(get_hermes_home(), failed={}, missing=(), preserved=0)
    secrets = client.get("/api/status").json()["components"]["secrets"]
    assert secrets == {"status": "ok", "failed_sources": [], "preserved_count": 0, "missing_count": 0}
