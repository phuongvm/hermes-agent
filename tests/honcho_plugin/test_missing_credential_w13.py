"""W1.3: Honcho ``missing_credential`` guard when ``HONCHO_API_KEY`` is secret-source-managed."""

from __future__ import annotations

import logging
import sys
import types
from unittest.mock import MagicMock

import pytest

from hermes_cli import env_loader, secret_source_health
from plugins.memory.honcho import client as honcho_client
from plugins.memory.honcho.client import (
    HonchoClientConfig,
    get_honcho_client,
    reset_honcho_client,
    resolve_effective_api_key,
)

_SAMPLE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiJ0ZXN0In0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)


class _Clock:
    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _clean_honcho_state(monkeypatch):
    clock = _Clock()
    env_loader.reset_secret_source_cache()
    secret_source_health.forget()
    reset_honcho_client()
    if hasattr(honcho_client, "_reset_missing_credential_log_for_tests"):
        honcho_client._reset_missing_credential_log_for_tests()
    monkeypatch.setattr(honcho_client, "_missing_cred_clock", clock, raising=False)
    monkeypatch.delenv("HONCHO_API_KEY", raising=False)
    monkeypatch.delenv("HONCHO_LOCAL_AUTH", raising=False)
    yield clock
    reset_honcho_client()
    env_loader.reset_secret_source_cache()
    secret_source_health.forget()
    if hasattr(honcho_client, "_reset_missing_credential_log_for_tests"):
        honcho_client._reset_missing_credential_log_for_tests()


def _write_vw_honcho_config(home) -> None:
    (home / "config.yaml").write_text(
        "secrets:\n"
        "  vaultwarden:\n"
        "    enabled: true\n"
        "    override_existing: true\n"
        "    env:\n"
        "      HONCHO_API_KEY: honcho-jwt-ref\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("unresolved_val", [None, "", "   ", "__VAULTWARDEN_MANAGED__"])
@pytest.mark.parametrize("url", ["http://192.168.100.110:8008", "https://honcho.example.com"])
def test_secret_managed_unresolved_honcho_key_returns_missing_credential(
    tmp_path, monkeypatch, unresolved_val, url
):
    home = tmp_path / ".hermes"
    home.mkdir()
    _write_vw_honcho_config(home)
    monkeypatch.setenv("HERMES_HOME", str(home))

    cfg = HonchoClientConfig(
        host="hermes",
        api_key=unresolved_val,
        base_url=url,
        raw={"hosts": {"hermes": {"workspace": "ws"}}},
    )
    assert resolve_effective_api_key(cfg, honcho_cfg={}) == (None, "missing_credential")


def test_missing_credential_warning_rate_limited_and_blocks_401_client_build(
    tmp_path, monkeypatch, caplog, _clean_honcho_state
):
    home = tmp_path / ".hermes"
    home.mkdir()
    _write_vw_honcho_config(home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    caplog.set_level(logging.WARNING, logger="plugins.memory.honcho.client")

    mock_sdk = MagicMock(name="HonchoSDK")
    monkeypatch.setitem(sys.modules, "honcho", types.SimpleNamespace(Honcho=mock_sdk))

    cfg = HonchoClientConfig(
        host="hermes_coder",
        api_key=None,
        base_url="http://192.168.100.110:8008",
        workspace_id="ws",
        raw={"hosts": {"hermes_coder": {"workspace": "ws"}}},
    )

    # Simulate 29 session attempts while Vaultwarden is locked: 0 SDK builds, 1 warning line.
    for _ in range(29):
        with pytest.raises(ValueError, match="HONCHO_API_KEY"):
            get_honcho_client(cfg)
    assert mock_sdk.call_count == 0
    warns = [r.getMessage() for r in caplog.records if "HONCHO_API_KEY" in r.getMessage()]
    assert len(warns) == 1
    assert "suppressed=" in warns[0]

    # Advance past the 300s window: next attempt logs suppressed=28.
    _clean_honcho_state.now += 301.0
    with pytest.raises(ValueError, match="HONCHO_API_KEY"):
        get_honcho_client(cfg)
    warns = [r.getMessage() for r in caplog.records if "HONCHO_API_KEY" in r.getMessage()]
    assert len(warns) == 2
    assert "suppressed=28" in warns[1]

    # Once secret self-heals to a valid JWT, get_honcho_client builds cleanly.
    healed_cfg = HonchoClientConfig(
        host="hermes_coder",
        api_key=_SAMPLE_JWT,
        base_url="http://192.168.100.110:8008",
        workspace_id="ws",
        raw={"hosts": {"hermes_coder": {"workspace": "ws"}}},
    )
    get_honcho_client(healed_cfg)
    mock_sdk.assert_called_once()
    assert mock_sdk.call_args.kwargs["api_key"] == _SAMPLE_JWT


def test_v11_explicit_empty_opt_out_and_explicit_honcho_json_keys_preserved(
    tmp_path, monkeypatch
):
    home = tmp_path / ".hermes"
    home.mkdir()
    _write_vw_honcho_config(home)
    monkeypatch.setenv("HERMES_HOME", str(home))

    # V11(a): explicit apiKey: "" on host block still opts into keyless local_placeholder.
    cfg_opt_out = HonchoClientConfig(
        host="hermes",
        api_key=None,
        base_url="http://192.168.100.110:8008",
        raw={"hosts": {"hermes": {"apiKey": ""}}},
    )
    assert resolve_effective_api_key(cfg_opt_out, honcho_cfg={}) == ("local", "local_placeholder")

    # V11(b): explicit static key in honcho.json still wins.
    cfg_explicit = HonchoClientConfig(
        host="hermes",
        api_key="explicit-honcho-json-key",
        base_url="http://192.168.100.110:8008",
        raw={"hosts": {"hermes": {"apiKey": "explicit-honcho-json-key"}}},
    )
    assert resolve_effective_api_key(cfg_explicit, honcho_cfg={}) == (
        "explicit-honcho-json-key",
        "honcho_json",
    )

    # V11(c): non-JWT env key without opt-in still guards with local_placeholder; with opt-in uses env_opt_in.
    cfg_opaque = HonchoClientConfig(
        host="hermes",
        api_key="opaque-non-jwt-key",
        base_url="http://192.168.100.110:8008",
        raw={},
    )
    assert resolve_effective_api_key(cfg_opaque, honcho_cfg={}) == ("local", "local_placeholder")
    assert resolve_effective_api_key(cfg_opaque, honcho_cfg={"use_env_api_key": True}) == (
        "opaque-non-jwt-key",
        "env_opt_in",
    )
