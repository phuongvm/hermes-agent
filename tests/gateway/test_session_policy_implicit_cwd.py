"""Implicit client ``cwd`` (``cwd_explicit: false``) never bricks cross-host or stale-folder session creation."""
import json
from types import SimpleNamespace

import pytest

from gateway.session_policy import build_policy, policy_for_source
from persistence.core.errors import AuthorityRefusal
from tests.gateway.fixtures.storage_handles import storage_handle

WINDOWS_CLIENT_CWD = r"Z:\foreign-windows-host\devops-support\optimality"
POSIX_CLIENT_CWD = "/home/ubuntu/devops-support/optimality"


def test_implicit_foreign_or_missing_cwd_falls_back_to_profile_or_agent_cwd(tmp_path, monkeypatch):
    agent_cwd = tmp_path / "agent-default"
    agent_cwd.mkdir()
    # Even if the daemon's fallback directory looks like a repo under coding_context=focus,
    # falling back to resolve_agent_cwd() must not treat it as a client-named coding workspace.
    (agent_cwd / "pyproject.toml").write_text("[project]\nname = 'daemon'\n", encoding="utf-8")
    monkeypatch.chdir(agent_cwd)
    monkeypatch.delenv("TERMINAL_CWD", raising=False)

    default_home = tmp_path / "default-home"
    default_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(default_home))

    missing_cwd = str(tmp_path / "deleted-ambient-folder")
    cfg = {"agent": {"coding_context": "focus"}, "platform_toolsets": {"gui": ["terminal"]}}

    for inherited in (WINDOWS_CLIENT_CWD, POSIX_CLIENT_CWD, missing_cwd):
        policy = build_policy(
            {"source": "gui", "cwd": inherited, "cwd_explicit": False, "model": "fixture"},
            cfg,
            workspace_posture=True,
        )
        assert policy.cwd == str(agent_cwd), inherited
        assert json.loads(policy.terminal_json)["TERMINAL_CWD"] == str(agent_cwd)
        assert policy.coding_posture is False

    # Same-host inherited directory that actually exists on this host still stands when the profile is default.
    same_host_client = tmp_path / "same-host-client"
    same_host_client.mkdir()
    same_host_policy = build_policy(
        {"source": "gui", "cwd": str(same_host_client), "cwd_explicit": False, "model": "fixture"},
        cfg,
    )
    assert same_host_policy.cwd == str(same_host_client)

    # Named profile with an existing configured terminal.cwd beats both foreign and missing inherited cwds.
    named_home = tmp_path / "root" / "profiles" / "work"
    named_home.mkdir(parents=True)
    profile_workspace = tmp_path / "profile-workspace"
    profile_workspace.mkdir()
    (named_home / "config.yaml").write_text(
        json.dumps({"terminal": {"cwd": str(profile_workspace)}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(named_home))

    for inherited in (WINDOWS_CLIENT_CWD, POSIX_CLIENT_CWD, missing_cwd):
        policy = build_policy(
            {"source": "gui", "cwd": inherited, "cwd_explicit": False, "model": "fixture"},
            cfg,
        )
        assert policy.cwd == str(profile_workspace), inherited
        assert json.loads(policy.terminal_json)["TERMINAL_CWD"] == str(profile_workspace)


def test_explicit_omitted_or_non_string_cwd_still_refuses_strictly(tmp_path, monkeypatch):
    agent_cwd = tmp_path / "agent-default"
    agent_cwd.mkdir()
    monkeypatch.chdir(agent_cwd)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    missing = str(tmp_path / "does-not-exist")
    for bad_params in (
        {"source": "gui", "cwd": missing, "cwd_explicit": True},
        {"source": "gui", "cwd": missing},
        {"source": "gui", "cwd": "relative/folder", "cwd_explicit": True},
        {"source": "gui", "cwd": "relative/folder"},
        {"source": "gui", "cwd": missing, "cwd_explicit": "false"},
        {"source": "gui", "cwd": 123, "cwd_explicit": False},
        {"source": "gui", "cwd": None, "cwd_explicit": False},
        {"source": "gui", "cwd": [ str(agent_cwd) ], "cwd_explicit": False},
    ):
        with pytest.raises(AuthorityRefusal) as caught:
            build_policy(bad_params, {})
        assert caught.value.reason == "invalid_params"
        assert caught.value.field == "cwd"


@pytest.mark.asyncio
async def test_session_create_rpc_admits_foreign_implicit_cwd_and_refuses_explicit(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import SessionAuthority
    from gateway.session_controls import AuthorityConnection

    agent_cwd = tmp_path / "linux-secondary-home"
    agent_cwd.mkdir()
    monkeypatch.chdir(agent_cwd)
    monkeypatch.delenv("TERMINAL_CWD", raising=False)

    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text(json.dumps({"model": {"default": "m"}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(run, "_hermes_home", home)

    store = SessionStore(home / "sessions", GatewayConfig())
    db = store.persistence
    runner = SimpleNamespace(
        session_store=store,
        _session_db=db,
        adapters={},
        _draining=False,
        _evict_cached_agent=lambda route: None,
        _cached_agent_for=lambda route: None,
        _handle_message=None,
        _peek_session_state=lambda key: None,
    )
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = SessionAuthority(
        runner,
        profile_id=str(home),
        instance_id="secondary",
        persistence=storage_handle(home),
        epoch=db.runtime.begin_epoch(instance_id="secondary"),
    )
    runner.session_authority = authority
    owner = AuthorityConnection(authority, object(), {"user_id": "human"})

    try:
        foreign_missing = str(tmp_path / "windows-primary-only")
        admitted = await owner.dispatch({
            "id": 1,
            "method": "session.create",
            "params": {
                "request_id": "implicit-foreign",
                "source": "gui",
                "cwd": foreign_missing,
                "cwd_explicit": False,
                "model": "m",
                "toolsets": [],
            },
        })
        assert "result" in admitted, admitted
        live = authority.sessions[admitted["result"]["session_id"]]
        policy = policy_for_source(runner, live.source)
        assert policy.cwd == str(agent_cwd)

        refused = await owner.dispatch({
            "id": 2,
            "method": "session.create",
            "params": {
                "request_id": "explicit-foreign",
                "source": "gui",
                "cwd": foreign_missing,
                "cwd_explicit": True,
                "model": "m",
                "toolsets": [],
            },
        })
        assert refused["error"]["data"]["reason"] == "invalid_params"
        assert refused["error"]["data"]["field"] == "cwd"
    finally:
        await owner.close()
        store.close_all_db_handles()
