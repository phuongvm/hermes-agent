"""W1.3: Rate-limit ``key_env ... empty/unset`` warning spam while preserving fail-closed preflight."""

from __future__ import annotations

import logging

import pytest

from hermes_cli import runtime_provider_custom as rpc
from hermes_cli.auth import AuthError
from hermes_cli.runtime_provider_missing_key import (
    NO_KEY_PLACEHOLDER,
    raise_if_declared_key_missing,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 2000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _reset_key_env_ratelimit(monkeypatch):
    clock = _Clock()
    if hasattr(rpc, "_reset_empty_key_env_log_for_tests"):
        rpc._reset_empty_key_env_log_for_tests()
    monkeypatch.setattr(rpc, "_empty_key_env_clock", clock, raising=False)
    monkeypatch.delenv("AI_ROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OTHER_ROUTER_KEY", raising=False)
    yield clock
    if hasattr(rpc, "_reset_empty_key_env_log_for_tests"):
        rpc._reset_empty_key_env_log_for_tests()


def test_empty_key_env_warning_rate_limited_per_home_and_key_env(
    tmp_path, monkeypatch, caplog, _reset_key_env_ratelimit
):
    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    home_a.mkdir()
    home_b.mkdir()
    caplog.set_level(logging.WARNING, logger="hermes_cli.runtime_provider")

    entry = {"key_env": "AI_ROUTER_API_KEY"}
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    for _ in range(20):
        assert rpc._key_env_secret(entry, "custom provider 'ai-router'") == ""

    records_a = [r.getMessage() for r in caplog.records if "AI_ROUTER_API_KEY" in r.getMessage()]
    assert len(records_a) == 1

    # Different key_env on same home still logs immediately.
    assert rpc._key_env_secret({"key_env": "OTHER_ROUTER_KEY"}, "custom provider 'other'") == ""
    assert sum("OTHER_ROUTER_KEY" in r.getMessage() for r in caplog.records) == 1

    # Different home with same key_env logs independently.
    monkeypatch.setenv("HERMES_HOME", str(home_b))
    assert rpc._key_env_secret(entry, "custom provider 'ai-router'") == ""
    records_all = [r.getMessage() for r in caplog.records if "AI_ROUTER_API_KEY" in r.getMessage()]
    assert len(records_all) == 2

    # After 300s window on home_a, warning re-emits with suppressed=19.
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    _reset_key_env_ratelimit.now += 301.0
    assert rpc._key_env_secret(entry, "custom provider 'ai-router'") == ""
    records_a_after = [r.getMessage() for r in caplog.records if "AI_ROUTER_API_KEY" in r.getMessage()]
    assert len(records_a_after) == 3
    assert "suppressed=19" in records_a_after[-1]


def test_routed_profile_and_cron_preflight_remain_fail_closed_during_log_suppression(
    tmp_path, monkeypatch, caplog
):
    from agent import secret_scope
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    launch_home = tmp_path / "launch"
    routed_home = launch_home / "profiles" / "coder"
    routed_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    caplog.set_level(logging.WARNING, logger="hermes_cli.runtime_provider")

    cfg = {
        "custom_providers": [
            {
                "name": "ai-router",
                "base_url": "http://192.168.100.110:20128/v1",
                "key_env": "AI_ROUTER_API_KEY",
            }
        ]
    }
    runtime = {
        "provider": "custom",
        "api_key": NO_KEY_PLACEHOLDER,
        "base_url": "http://192.168.100.110:20128/v1",
        "source": "custom_provider:ai-router",
    }

    was_active = secret_scope.is_multiplex_active()
    secret_scope.set_multiplex_active(True)
    tok_home = set_hermes_home_override(str(routed_home))
    tok_scope = secret_scope.set_secret_scope({})
    try:
        for _ in range(5):
            assert rpc._key_env_secret({"key_env": "AI_ROUTER_API_KEY"}, "custom provider 'ai-router'") == ""
            with pytest.raises(AuthError) as exc_info:
                raise_if_declared_key_missing("ai-router", runtime, {}, cfg)
            assert exc_info.value.code == "missing_api_key"
    finally:
        secret_scope.reset_secret_scope(tok_scope)
        reset_hermes_home_override(tok_home)
        secret_scope.set_multiplex_active(was_active)

    warns = [r.getMessage() for r in caplog.records if "AI_ROUTER_API_KEY" in r.getMessage()]
    assert len(warns) == 1
