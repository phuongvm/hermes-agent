"""Regression tests for the `/api/status` platform `metrics` wire-contract guard.

Hermes Mobile (iOS) models `gateway_platforms[<name>].metrics` in Swift `Codable` strictly on
`api_server`'s run-metrics schema (`active_runs`, `stored_runs`, ...). Non-conforming `metrics`
dicts (such as pre-upgrade Buzz WebSocket reconnect telemetry or future third-party adapter dicts)
must be stripped from `metrics` and losslessly relocated to `transport_metrics` when absent.
"""
from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

import gateway.status as _gw_status
import hermes_cli.web_server_gateway as _web_server_gateway
import plugins.dashboard_auth.basic as basic_plugin
from gateway.status_report.payload import allowlisted_status
from hermes_cli.web_routers.status import _public_platform_entry

LAN = "http://192.168.50.220:9130"

API_SERVER_METRICS = {
    "host": "127.0.0.1",
    "port": 8642,
    "active_runs": 2,
    "stored_runs": 14,
    "last_request_at": "2026-12-17T12:00:00+00:00",
    "last_heartbeat": "2026-12-17T12:00:05+00:00",
    "metrics_today": {"requests": 9, "tokens": 512},
}

LEGACY_BUZZ_METRICS = {
    "reconnect_count": 3,
    "consecutive_failures": 0,
    "last_disconnect_at": "2026-12-17T11:58:00+00:00",
    "last_disconnect_code": "ws_connection_closed",
    "last_disconnect_reason": "no close frame received or sent",
    "last_reconnect_at": "2026-12-17T11:58:02+00:00",
    "last_downtime_s": 2.1,
}


def test_is_run_metrics_payload_accepts_only_int_non_bool_run_counters():
    from hermes_cli.web_routers.status import _is_run_metrics_payload
    assert _is_run_metrics_payload({"active_runs": 0, "stored_runs": 0}) is True
    assert _is_run_metrics_payload(API_SERVER_METRICS) is True

    # Python bool is a subclass of int; both must be rejected explicitly.
    assert _is_run_metrics_payload({"active_runs": True, "stored_runs": 0}) is False
    assert _is_run_metrics_payload({"active_runs": 0, "stored_runs": False}) is False
    assert _is_run_metrics_payload({"active_runs": "0", "stored_runs": 0}) is False
    assert _is_run_metrics_payload({"active_runs": 0}) is False
    assert _is_run_metrics_payload(LEGACY_BUZZ_METRICS) is False
    assert _is_run_metrics_payload(None) is False
    assert _is_run_metrics_payload([]) is False


def test_public_platform_entry_preserves_conforming_api_server_metrics():
    raw = {
        "state": "connected",
        "metrics": copy.deepcopy(API_SERVER_METRICS),
        "writer_pid": 4242,
        "writer_start_time": 100.0,
    }
    projected = _public_platform_entry(raw)
    assert projected["metrics"] == API_SERVER_METRICS
    assert "transport_metrics" not in projected
    assert "writer_pid" not in projected
    assert "writer_start_time" not in projected


def test_public_platform_entry_relocates_non_conforming_dict_without_mutating_input():
    original = {
        "state": "connected",
        "listener_base": "wss://relay.example",
        "metrics": copy.deepcopy(LEGACY_BUZZ_METRICS),
        "writer_pid": 4242,
        "writer_start_time": 100.0,
    }
    snapshot_before = copy.deepcopy(original)

    projected = _public_platform_entry(original)

    assert "metrics" not in projected
    assert projected["transport_metrics"] == LEGACY_BUZZ_METRICS
    assert projected["listener_base"] == "wss://relay.example"
    assert original == snapshot_before


def test_public_platform_entry_does_not_overwrite_existing_transport_metrics():
    canonical_transport = {"reconnect_count": 7, "consecutive_failures": 0}
    stale_metrics = {"reconnect_count": 1, "consecutive_failures": 2}
    projected = _public_platform_entry(
        {
            "state": "connected",
            "metrics": stale_metrics,
            "transport_metrics": canonical_transport,
        }
    )
    assert "metrics" not in projected
    assert projected["transport_metrics"] == canonical_transport


@pytest.mark.parametrize(
    "invalid_metrics",
    [
        None,
        {},
        [],
        ["bad"],
        "invalid",
        True,
        False,
        0,
        42,
    ],
)
def test_public_platform_entry_strips_null_empty_or_non_dict_metrics_without_transport_metrics(
    invalid_metrics,
):
    projected = _public_platform_entry({"state": "connected", "metrics": invalid_metrics})
    assert "metrics" not in projected
    assert "transport_metrics" not in projected


def test_public_platform_entry_relocates_bool_counter_dict_to_transport_metrics():
    bad_bool_metrics = {"active_runs": True, "stored_runs": 2}
    projected = _public_platform_entry({"state": "connected", "metrics": bad_bool_metrics})
    assert "metrics" not in projected
    assert projected["transport_metrics"] == bad_bool_metrics


@pytest.fixture(scope="module")
def password_hash():
    return basic_plugin.hash_password("pw")


@pytest.fixture
def status_client(password_hash, monkeypatch):
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth import clear_providers, register_provider
    from hermes_cli.dashboard_auth.routes import _reset_password_rate_limit

    monkeypatch.delenv("HERMES_DASHBOARD_PUBLIC_URL", raising=False)
    for key, value in (
        ("bound_host", "0.0.0.0"),
        ("bound_port", 9130),
        ("auth_required", True),
        ("trusted_public_hosts", frozenset()),
    ):
        monkeypatch.setattr(web_server.app.state, key, value, raising=False)
    for key in ("ui_surface", "listener_public_url", "webapp_home"):
        if hasattr(web_server.app.state, key):
            monkeypatch.delattr(web_server.app.state, key)

    runtime_doc = {
        "gateway_state": "running",
        "updated_at": "2026-12-17T12:00:00+00:00",
        "platforms": {
            "api_server": {
                "state": "connected",
                "updated_at": "2026-12-17T12:00:00+00:00",
                "metrics": copy.deepcopy(API_SERVER_METRICS),
                "writer_pid": 5150,
                "writer_start_time": 1.0,
            },
            "buzz": {
                "state": "connected",
                "updated_at": "2026-12-17T12:00:00+00:00",
                "listener_base": "wss://relay.example",
                "metrics": copy.deepcopy(LEGACY_BUZZ_METRICS),
                "writer_pid": 5150,
                "writer_start_time": 1.0,
            },
        },
    }
    monkeypatch.setattr(_gw_status, "get_running_pid_cached", lambda *a, **k: 5150)
    monkeypatch.setattr(_gw_status, "read_runtime_status", lambda *a, **k: copy.deepcopy(runtime_doc))
    monkeypatch.setattr(
        _web_server_gateway,
        "_load_configured_gateway_platforms",
        lambda: {"api_server", "buzz"},
    )
    monkeypatch.setattr(
        _web_server_gateway,
        "_collect_profile_gateway_topology_cached",
        lambda: {
            "profiles": ["default", "ops"],
            "parked_profiles": [],
            "gateway_mode": "multiple",
            "gateways": [],
            "multiplex_standalone_reason": None,
            "profile_platforms": {
                "ops": {
                    "buzz": {
                        "state": "retrying",
                        "error_code": "ws_connection_closed",
                        "updated_at": "2026-12-17T12:00:00+00:00",
                        "metrics": {"reconnect_count": 1, "consecutive_failures": 2},
                        "writer_pid": 6160,
                    },
                    "api_server": {
                        "state": "connected",
                        "updated_at": "2026-12-17T12:00:00+00:00",
                        "metrics": {"active_runs": 0, "stored_runs": 5},
                        "writer_pid": 6160,
                    },
                }
            },
        },
    )
    clear_providers()
    register_provider(
        basic_plugin.BasicAuthProvider(
            username="admin", password_hash=password_hash, secret=b"s" * 32
        )
    )
    _reset_password_rate_limit()
    yield TestClient(web_server.app, base_url=LAN)
    clear_providers()


def test_authenticated_api_status_enforces_metrics_contract_across_single_and_merged_profiles(
    status_client,
):
    login = status_client.post(
        "/auth/password-login",
        json={"provider": "basic", "username": "admin", "password": "pw"},
    )
    assert login.status_code == 200, login.text

    resp = status_client.get("/api/status")
    assert resp.status_code == 200
    platforms = resp.json()["gateway_platforms"]

    assert platforms["api_server"]["metrics"] == API_SERVER_METRICS
    assert "transport_metrics" not in platforms["api_server"]

    assert "metrics" not in platforms["buzz"]
    assert platforms["buzz"]["transport_metrics"] == LEGACY_BUZZ_METRICS

    assert "metrics" not in platforms["ops:buzz"]
    assert platforms["ops:buzz"]["transport_metrics"] == {
        "reconnect_count": 1,
        "consecutive_failures": 2,
    }

    assert platforms["ops:api_server"]["metrics"] == {"active_runs": 0, "stored_runs": 5}
    assert "transport_metrics" not in platforms["ops:api_server"]


def test_unauthenticated_api_status_and_status_report_redact_both_metrics_and_transport_metrics(
    status_client,
):
    anon_resp = status_client.get("/api/status")
    assert anon_resp.status_code == 200
    anon_platforms = anon_resp.json()["gateway_platforms"]

    for key in ("api_server", "buzz", "ops:buzz", "ops:api_server"):
        assert "metrics" not in anon_platforms[key]
        assert "transport_metrics" not in anon_platforms[key]

    report_body = allowlisted_status(
        {
            "gateway_running": True,
            "gateway_state": "running",
            "gateway_exit_reason": None,
            "gateway_platforms": {
                "api_server": {"state": "connected", "metrics": copy.deepcopy(API_SERVER_METRICS)},
                "buzz": {
                    "state": "connected",
                    "transport_metrics": copy.deepcopy(LEGACY_BUZZ_METRICS),
                },
            },
        }
    )
    for key in ("api_server", "buzz"):
        assert "metrics" not in report_body["gateway_platforms"][key]
        assert "transport_metrics" not in report_body["gateway_platforms"][key]
