"""Unit tests for self-relay prevention, HostTenantPolicy, and registry auto-heal."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hermes_cli import gateway_connections_policy as policy
from hermes_cli.gateway_connections_normalize import normalize_registry


def test_own_self_urls_combines_dashboard_webapp_and_app_state(monkeypatch, tmp_path):
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        "dashboard:\n"
        "  public_url: https://Hermes-Dashboard.Inspire-Robotics.com:443/\n"
        "webapp:\n"
        "  enabled: true\n"
        "  host: 127.0.0.1\n"
        "  port: 9120\n"
        "  public_url: https://hermes-web.inspire-robotics.com/\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_DASHBOARD_PUBLIC_URL", raising=False)

    app_state = SimpleNamespace(listener_public_url="https://alt-web.inspire-robotics.com:443/")
    urls = policy.own_self_urls(app_state)
    assert urls == frozenset(
        {
            "https://hermes-dashboard.inspire-robotics.com",
            "https://hermes-web.inspire-robotics.com",
            "https://alt-web.inspire-robotics.com",
        }
    )


def test_own_self_urls_resolves_root_config_from_profile_home(monkeypatch, tmp_path):
    root = tmp_path / "root"
    profile_home = root / "profiles" / "coder"
    profile_home.mkdir(parents=True)
    (root / "config.yaml").write_text(
        "dashboard:\n  public_url: https://hermes-dashboard.inspire-robotics.com/\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(profile_home))
    monkeypatch.delenv("HERMES_DASHBOARD_PUBLIC_URL", raising=False)

    assert "https://hermes-dashboard.inspire-robotics.com" in policy.own_self_urls(root=root)


@pytest.mark.parametrize(
    "candidate, expected",
    [
        ("https://hermes-dashboard.inspire-robotics.com", True),
        ("HTTPS://HERMES-DASHBOARD.INSPIRE-ROBOTICS.COM:443///", True),
        ("https://hermes-dashboard.inspire-robotics.com:8443", False),
        ("http://hermes-dashboard.inspire-robotics.com:80/", False),
        ("https://hermes-vm-01-dashboard.inspire-robotics.com", False),
        ("", False),
        (None, False),
    ],
)
def test_is_self_relay_url_canonicalizes_scheme_host_default_port_and_slash(candidate, expected):
    self_urls = frozenset({"https://hermes-dashboard.inspire-robotics.com"})
    assert policy.is_self_relay_url(candidate, self_urls) is expected


def test_host_tenant_policy_infers_inspire_robotics_fail_closed_from_public_url(monkeypatch, tmp_path):
    home = tmp_path / "ir-host"
    home.mkdir()
    (home / "config.yaml").write_text(
        "dashboard:\n  public_url: https://hermes-dashboard.inspire-robotics.com/\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))

    resolved = policy.resolve_host_tenant_policy()
    assert resolved.tenant == "inspire-robotics"
    assert "ptdev.vip" in resolved.denied_remote_domains

    assert policy.is_remote_url_allowed("https://hermes-vm-01-dashboard.inspire-robotics.com", resolved) is True
    assert policy.is_remote_url_allowed("https://intel-dashboard.ptdev.vip", resolved) is False
    assert policy.is_remote_url_allowed("https://agent4070-dashboard.ptdev.vip:443/", resolved) is False
    assert policy.is_remote_url_allowed("https://intel-dashboard.ptdev.vip.", resolved) is False
    assert policy.is_remote_url_allowed("https://ptdev.vip", resolved) is False


def test_host_tenant_policy_keeps_inspire_robotics_blocking_ptdev_even_if_misconfigured(monkeypatch, tmp_path):
    home = tmp_path / "ir-strict"
    home.mkdir()
    (home / "config.yaml").write_text(
        "dashboard:\n"
        "  tenant: inspire-robotics\n"
        "  allowed_remote_tenants:\n"
        "    - inspire-robotics\n"
        "    - ptdev\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))

    resolved = policy.resolve_host_tenant_policy()
    assert resolved.tenant == "inspire-robotics"
    assert policy.is_remote_url_allowed("https://intel-dashboard.ptdev.vip", resolved) is False


def test_ptdev_default_vs_authorized_cross_tenant_operator_workstation(monkeypatch, tmp_path):
    restricted_home = tmp_path / "nuc"
    restricted_home.mkdir()
    (restricted_home / "config.yaml").write_text(
        "dashboard:\n"
        "  tenant: ptdev\n"
        "  public_url: https://intel-dashboard.ptdev.vip\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(restricted_home))

    nuc_policy = policy.resolve_host_tenant_policy()
    assert nuc_policy.tenant == "ptdev"
    assert policy.is_remote_url_allowed("https://hp15s-dashboard.ptdev.vip", nuc_policy) is True
    assert policy.is_remote_url_allowed("https://hermes-dashboard.inspire-robotics.com", nuc_policy) is False

    # Operator workstation (agent4070) explicitly authorizes both ptdev and inspire-robotics in config.yaml.
    operator_home = tmp_path / "agent4070"
    operator_home.mkdir()
    (operator_home / "config.yaml").write_text(
        "dashboard:\n"
        "  tenant: ptdev\n"
        "  public_url: https://agent4070-dashboard.ptdev.vip\n"
        "  allowed_remote_tenants:\n"
        "    - ptdev\n"
        "    - inspire-robotics\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(operator_home))
    operator_policy = policy.resolve_host_tenant_policy()
    assert operator_policy.tenant == "ptdev"
    assert policy.is_remote_url_allowed("https://intel-dashboard.ptdev.vip", operator_policy) is True
    assert policy.is_remote_url_allowed("https://hermes-dashboard.inspire-robotics.com", operator_policy) is True


def test_unknown_explicit_tenant_fails_closed_against_fleet_domains(monkeypatch, tmp_path):
    home = tmp_path / "unknown"
    home.mkdir()
    (home / "config.yaml").write_text("dashboard:\n  tenant: bogus-tenant\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))

    resolved = policy.resolve_host_tenant_policy()
    assert policy.is_remote_url_allowed("https://intel-dashboard.ptdev.vip", resolved) is False
    assert policy.is_remote_url_allowed("https://hermes-dashboard.inspire-robotics.com", resolved) is False


def test_heal_registry_strips_self_relay_and_cross_tenant_rows_and_demotes_primary_and_last_used():
    raw = normalize_registry(
        {
            "version": 2,
            "primary": "ir-workspace-template",
            "launchMode": "last-used",
            "lastUsed": "ptdev-leak",
            "connections": [
                {"id": "local", "kind": "local", "label": "asus-vb"},
                {
                    "id": "ir-workspace-template",
                    "kind": "remote",
                    "label": "IR Self",
                    "url": "https://Hermes-Dashboard.Inspire-Robotics.com:443/",
                    "authMode": "oauth",
                },
                {
                    "id": "ptdev-leak",
                    "kind": "remote",
                    "label": "Agent 4070",
                    "url": "https://agent4070-dashboard.ptdev.vip",
                    "authMode": "oauth",
                },
                {
                    "id": "ir-peer",
                    "kind": "remote",
                    "label": "IR VM 01",
                    "url": "https://hermes-vm-01-dashboard.inspire-robotics.com",
                    "authMode": "oauth",
                },
                {
                    "id": "ssh-box",
                    "kind": "ssh",
                    "label": "SSH Box",
                    "host": "10.0.0.12",
                    "user": "ubuntu",
                },
            ],
        }
    )

    self_urls = frozenset({"https://hermes-dashboard.inspire-robotics.com"})
    ir_policy = policy.HostTenantPolicy(
        tenant="inspire-robotics",
        allowed_remote_tenants=("inspire-robotics",),
        allowed_remote_domains=("inspire-robotics.com",),
        denied_remote_domains=("ptdev.vip",),
    )

    healed = policy.heal_registry(raw, self_urls=self_urls, tenant_policy=ir_policy, quarantine=True)
    assert [c["id"] for c in healed["connections"]] == ["local", "ir-peer", "ssh-box"]
    assert healed["primary"] == "local"
    assert healed["lastUsed"] == "local"
    reasons = {(q["reason"], q["entry"]["id"]) for q in healed.get("quarantined", [])}
    assert ("self-relay-auto-healed", "ir-workspace-template") in reasons
    assert ("cross-tenant-blocked", "ptdev-leak") in reasons

    # Idempotent on already-healed registry (does not duplicate quarantine entries).
    again = policy.heal_registry(healed, self_urls=self_urls, tenant_policy=ir_policy, quarantine=True)
    assert again == healed
