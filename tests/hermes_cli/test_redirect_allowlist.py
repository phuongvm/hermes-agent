"""Unit tests for ``hermes_cli.dashboard_auth.redirect_allowlist``.

Covers:
  * Fail-closed default ``dashboard.oauth.allowed_webapp_redirect_origins == []``.
  * ``normalize_webapp_redirect_origin`` canonicalization and malformed-origin rejection.
  * ``resolve_allowed_webapp_redirect_origins`` env override, blank-env fallthrough,
    deduplicated malformed warnings, and mtime hot-reload via ``load_config()``.
  * ``validate_native_redirect_uri`` untouched loopback delegation, strict reject-only
    HTTPS authority + exact callback path matching, and uniform 400 error responses.
"""

from __future__ import annotations

import logging
import os

import pytest
import yaml
from fastapi import HTTPException

from hermes_cli.config_defaults import DEFAULT_CONFIG
from hermes_cli.dashboard_auth import redirect_allowlist
from hermes_cli.dashboard_auth.routes import _validate_loopback_redirect_uri


@pytest.fixture(autouse=True)
def _isolated_hermes_home(monkeypatch, tmp_path):
    home = tmp_path / "hermes_home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv(redirect_allowlist.ENV_ALLOWED_WEBAPP_REDIRECT_ORIGINS, raising=False)
    if hasattr(redirect_allowlist, "_warned_malformed_redirect_origins"):
        redirect_allowlist._warned_malformed_redirect_origins.clear()
    yield home


def _write_yaml_origins(home, origins, *, bump_ns: int = 0) -> None:
    cfg_path = home / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump({"dashboard": {"oauth": {"allowed_webapp_redirect_origins": origins}}}),
        encoding="utf-8",
    )
    if bump_ns:
        st = cfg_path.stat()
        os.utime(cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + bump_ns))


def test_default_config_allowed_webapp_redirect_origins_is_empty_fail_closed():
    oauth_cfg = DEFAULT_CONFIG["dashboard"]["oauth"]
    assert "allowed_webapp_redirect_origins" in oauth_cfg
    assert oauth_cfg["allowed_webapp_redirect_origins"] == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://agent4070-web.ptdev.vip", "https://agent4070-web.ptdev.vip"),
        ("https://AGENT4070-WEB.PTDEV.VIP", "https://agent4070-web.ptdev.vip"),
        ("https://agent4070-web.ptdev.vip:443", "https://agent4070-web.ptdev.vip"),
        ("https://hermes-web.inspire-robotics.com:8443", "https://hermes-web.inspire-robotics.com:8443"),
    ],
)
def test_normalize_webapp_redirect_origin_accepts_and_canonicalizes_valid_origins(raw: str, expected: str):
    assert redirect_allowlist.normalize_webapp_redirect_origin(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "http://agent4070-web.ptdev.vip",
        "ws://agent4070-web.ptdev.vip",
        "https://*.ptdev.vip",
        "https://agent4070-web.*.vip",
        "https://1.2.3.4",
        "https://127.0.0.1:9120",
        "https://[::1]:9120",
        "https://999.999.999.999",
        "https://intranet",
        "https://localhost",
        "https://agent4070-web.ptdev.vip.",
        "https://.agent4070-web.ptdev.vip",
        "https://agent4070-web..ptdev.vip",
        "https://agent4070-web.ptdev.vip:",
        "https://agent4070-web.ptdev.vip:0",
        "https://agent4070-web.ptdev.vip:65536",
        "https://agent4070-web.ptdev.vip:0443",
        "https://agent4070-web.ptdev.vip:08443",
        "https://agent4070-web.ptdev.vip/",
        "https://agent4070-web.ptdev.vip/path",
        "https://user:pass@agent4070-web.ptdev.vip",
        "https://@agent4070-web.ptdev.vip",
        "https://agent4070-web.ptdev.vip?x=1",
        "https://agent4070-web.ptdev.vip?",
        "https://agent4070-web.ptdev.vip#frag",
        "https://agent4070-web.ptdev.vip#",
        "https://agent4070-web%2eptdev.vip",
        "https://\u0430gent4070-web.ptdev.vip",
        "https://agent4070-web.ptdev.vip\\evil",
        "https://agent4070-web.ptdev.vip\r\n",
        " https://agent4070-web.ptdev.vip",
        'https://agent4070-web.ptdev.vip"x',
    ],
)
def test_normalize_webapp_redirect_origin_rejects_malformed_entries(raw: str):
    assert redirect_allowlist.normalize_webapp_redirect_origin(raw) == ""


def test_resolve_allowed_origins_defaults_empty(_isolated_hermes_home):
    origins = redirect_allowlist.resolve_allowed_webapp_redirect_origins()
    assert origins == frozenset()
    assert isinstance(origins, frozenset)


def test_resolve_allowed_origins_env_override_and_blank_env_fallthrough(monkeypatch, _isolated_hermes_home):
    _write_yaml_origins(_isolated_hermes_home, ["https://agent4070-web.ptdev.vip"])
    assert redirect_allowlist.resolve_allowed_webapp_redirect_origins() == frozenset(
        {"https://agent4070-web.ptdev.vip"}
    )

    monkeypatch.setenv(
        redirect_allowlist.ENV_ALLOWED_WEBAPP_REDIRECT_ORIGINS,
        "https://HERMES-WEB.INSPIRE-ROBOTICS.COM:443, https://portal-web.example.com:8443",
    )
    assert redirect_allowlist.resolve_allowed_webapp_redirect_origins() == frozenset(
        {"https://hermes-web.inspire-robotics.com", "https://portal-web.example.com:8443"}
    )

    # Non-empty invalid env overrides YAML and fails closed to empty set (never silently falls back).
    monkeypatch.setenv(redirect_allowlist.ENV_ALLOWED_WEBAPP_REDIRECT_ORIGINS, "http://insecure.example.com")
    assert redirect_allowlist.resolve_allowed_webapp_redirect_origins() == frozenset()

    # Blank / whitespace-only env falls through to config.yaml.
    monkeypatch.setenv(redirect_allowlist.ENV_ALLOWED_WEBAPP_REDIRECT_ORIGINS, "   ")
    assert redirect_allowlist.resolve_allowed_webapp_redirect_origins() == frozenset(
        {"https://agent4070-web.ptdev.vip"}
    )


def test_resolve_allowed_origins_drops_invalid_entries_and_warns_once_per_value(
    caplog, _isolated_hermes_home
):
    _write_yaml_origins(
        _isolated_hermes_home,
        [
            "https://AGENT4070-WEB.PTDEV.VIP:443",
            "http://agent4070-web.ptdev.vip",
            "https://*.ptdev.vip",
            "https://1.2.3.4",
            "https://intranet",
            "https://agent4070-web.ptdev.vip/path",
            "https://hermes-web.inspire-robotics.com",
        ],
    )
    with caplog.at_level(logging.WARNING, logger="hermes_cli.dashboard_auth"):
        first = redirect_allowlist.resolve_allowed_webapp_redirect_origins()
        second = redirect_allowlist.resolve_allowed_webapp_redirect_origins()

    assert first == frozenset(
        {"https://agent4070-web.ptdev.vip", "https://hermes-web.inspire-robotics.com"}
    )
    assert second == first
    assert len(caplog.records) == 5


def test_resolve_allowed_origins_hot_reloads_config_yaml_via_mtime(_isolated_hermes_home):
    assert redirect_allowlist.resolve_allowed_webapp_redirect_origins() == frozenset()

    _write_yaml_origins(_isolated_hermes_home, ["https://agent4070-web.ptdev.vip"], bump_ns=1_000_000_000)
    assert redirect_allowlist.resolve_allowed_webapp_redirect_origins() == frozenset(
        {"https://agent4070-web.ptdev.vip"}
    )

    _write_yaml_origins(
        _isolated_hermes_home,
        ["https://agent4070-web.ptdev.vip", "https://hermes-web.inspire-robotics.com"],
        bump_ns=2_000_000_000,
    )
    assert redirect_allowlist.resolve_allowed_webapp_redirect_origins() == frozenset(
        {"https://agent4070-web.ptdev.vip", "https://hermes-web.inspire-robotics.com"}
    )


def test_validate_native_redirect_uri_preserves_loopback_validation_untouched():
    for allowlist in (frozenset(), frozenset({"https://agent4070-web.ptdev.vip"})):
        assert (
            redirect_allowlist.validate_native_redirect_uri(
                "http://127.0.0.1:9120/webapp/gateway-connections/oauth/callback",
                allowed_origins=allowlist,
                loopback_validator=_validate_loopback_redirect_uri,
            )
            == "http://127.0.0.1:9120/webapp/gateway-connections/oauth/callback"
        )
        assert (
            redirect_allowlist.validate_native_redirect_uri(
                "HTTP://[::1]:53999/cb?x=1",
                allowed_origins=allowlist,
                loopback_validator=_validate_loopback_redirect_uri,
            )
            == "http://[::1]:53999/cb?x=1"
        )

    with pytest.raises(HTTPException) as empty_exc:
        redirect_allowlist.validate_native_redirect_uri(
            "",
            allowed_origins=frozenset({"https://agent4070-web.ptdev.vip"}),
            loopback_validator=_validate_loopback_redirect_uri,
        )
    assert empty_exc.value.status_code == 400
    assert empty_exc.value.detail == "redirect_uri required"

    # HTTP downgrade of an allowlisted public hostname still fails closed in loopback validator.
    with pytest.raises(HTTPException) as downgrade_exc:
        redirect_allowlist.validate_native_redirect_uri(
            "http://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback",
            allowed_origins=frozenset({"https://agent4070-web.ptdev.vip"}),
            loopback_validator=_validate_loopback_redirect_uri,
        )
    assert downgrade_exc.value.status_code == 400
    assert "agent4070-web.ptdev.vip" not in str(downgrade_exc.value.detail)


def test_validate_native_redirect_uri_accepts_exact_allowlisted_https_callback():
    allowlist = frozenset(
        {
            "https://agent4070-web.ptdev.vip",
            "https://hermes-web.inspire-robotics.com:8443",
        }
    )
    cb1 = "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback"
    cb2 = "https://hermes-web.inspire-robotics.com:8443/webapp/gateway-connections/oauth/callback"
    assert redirect_allowlist.validate_native_redirect_uri(cb1, allowed_origins=allowlist) == cb1
    assert redirect_allowlist.validate_native_redirect_uri(cb2, allowed_origins=allowlist) == cb2


@pytest.mark.parametrize(
    "bad_uri",
    [
        "https://evil.example/webapp/gateway-connections/oauth/callback",
        "https://agent4070-web.ptdev.vip.evil.example/webapp/gateway-connections/oauth/callback",
        "https://sub.agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback",
        "https://xagent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback",
        "https://agent4070-web.ptdev.vip:443/webapp/gateway-connections/oauth/callback",
        "https://agent4070-web.ptdev.vip:8443/webapp/gateway-connections/oauth/callback",
        "https://hermes-web.inspire-robotics.com/webapp/gateway-connections/oauth/callback",
        "https://hermes-web.inspire-robotics.com:08443/webapp/gateway-connections/oauth/callback",
        "https://AGENT4070-WEB.PTDEV.VIP/webapp/gateway-connections/oauth/callback",
        "HTTPS://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback",
        "https://agent4070-web.ptdev.vip:/webapp/gateway-connections/oauth/callback",
        "https://agent4070-web.ptdev.vip./webapp/gateway-connections/oauth/callback",
        "https://agent4070-web%2eptdev.vip/webapp/gateway-connections/oauth/callback",
        "https://\u0430gent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback",
        "https://agent4070-web.ptdev.vip@evil.example/webapp/gateway-connections/oauth/callback",
        "https://user:pass@agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback",
        "https://evil.example\\@agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback/",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback/extra",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback/..",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback/..%2fevil",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/%63allback",
        "https://agent4070-web.ptdev.vip//webapp/gateway-connections/oauth/callback",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback;m=1",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback?x=1",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback?",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback#frag",
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback#",
        "https://agent4070-web.ptdev.vip/auth/callback",
        "\thttps://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback",
    ],
)
def test_validate_native_redirect_uri_rejects_disallowed_https_with_uniform_400(bad_uri: str):
    populated = frozenset(
        {
            "https://agent4070-web.ptdev.vip",
            "https://hermes-web.inspire-robotics.com:8443",
        }
    )
    with pytest.raises(HTTPException) as exc_populated:
        redirect_allowlist.validate_native_redirect_uri(bad_uri, allowed_origins=populated)
    with pytest.raises(HTTPException) as exc_empty:
        redirect_allowlist.validate_native_redirect_uri(bad_uri, allowed_origins=frozenset())

    assert exc_populated.value.status_code == 400
    assert exc_populated.value.detail == "redirect_uri is not allowed"
    assert exc_empty.value.status_code == 400
    assert exc_empty.value.detail == exc_populated.value.detail
    assert "agent4070-web.ptdev.vip" not in str(exc_populated.value.detail)
    assert "inspire-robotics.com" not in str(exc_populated.value.detail)
