"""A Desktop-over-SSH ``serve --isolated`` backend retires itself once the install under it moved to
new code: nothing on its host may restart it (only the remote client holds its token), so without
this it runs the pre-update code against the updated tree until that client happens to reconnect.
It exits only between turns (the retirement fence proves idle and closes admission first), never
while an update is still in flight, and its client respawns it from the new code."""

from __future__ import annotations

import subprocess

from hermes_cli.web_server_skew_exit import should_retire_for_skew, start_code_skew_watchdog

_SKEW = ("aaaaaaaaaa", "bbbbbbbbbb")


class _Server:
    should_exit = False


class _Fence:
    """Retirement fence stand-in: ``idle`` answers prepare; commit records the exit permit."""

    def __init__(self, idle: bool):
        self.idle, self.committed = idle, False

    def prepare(self):
        return {"ok": True, "idle": True, "token": "t"} if self.idle else {"ok": False, "idle": False}

    def commit(self, token):
        self.committed = token == "t"
        return {"ok": self.committed}


def test_retires_only_on_a_proven_code_change_outside_an_update():
    assert should_retire_for_skew(skew=_SKEW, update_in_progress=False) is True
    # No drift, or an unreadable revision (detect_code_skew returns None for both): stay up.
    assert should_retire_for_skew(skew=None, update_in_progress=False) is False
    # The tree is mid-swap: respawning now would import a half-updated install.
    assert should_retire_for_skew(skew=_SKEW, update_in_progress=True) is False


def _run(fence, skews, *, update=False):
    server = _Server()
    seq = iter(skews)
    thread = start_code_skew_watchdog(
        server, skew_fn=lambda: next(seq, skews[-1]),
        update_probe=lambda: update, fence=fence, poll_s=0.01, max_polls=len(skews) + 2)
    thread.join(timeout=5)
    return server


def test_skew_retires_through_the_fence_after_two_consecutive_observations():
    fence = _Fence(idle=True)
    assert _run(fence, [_SKEW, _SKEW]).should_exit is True
    assert fence.committed is True  # admission closed before exit: no turn can start mid-teardown


def test_a_single_blip_does_not_retire():
    fence = _Fence(idle=True)
    assert _run(fence, [_SKEW, None, _SKEW, None]).should_exit is False
    assert fence.committed is False
    # Changing disk_rev mid-cutover resets the 2-poll stability count until the same target repeats.
    changing_fence = _Fence(idle=True)
    changing_server = _Server()
    changing_seq = iter([("aaaaaaaaaa", "bbbbbbbbbb"), ("aaaaaaaaaa", "cccccccccc")])
    start_code_skew_watchdog(
        changing_server,
        skew_fn=lambda: next(changing_seq, None),
        update_probe=lambda: False,
        fence=changing_fence,
        poll_s=0.0,
        max_polls=2,
    ).join(timeout=5)
    assert changing_server.should_exit is False
    assert changing_fence.committed is False


def test_a_busy_backend_waits_instead_of_cutting_off_its_client():
    fence = _Fence(idle=False)
    assert _run(fence, [_SKEW, _SKEW, _SKEW]).should_exit is False


def test_never_retires_while_an_update_is_in_flight():
    fence = _Fence(idle=True)
    assert _run(fence, [_SKEW, _SKEW, _SKEW], update=True).should_exit is False


def test_default_probe_retires_once_the_checkout_moves_past_the_boot_revision(tmp_path, monkeypatch):
    """The real wiring: the watchdog reads the boot revision the serve lifespan records
    (``gateway.code_skew``) against a checkout whose HEAD then moves."""
    from gateway import code_skew

    repo = tmp_path / "repo"
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "one"], check=True)
    monkeypatch.setattr(code_skew, "_PROJECT_ROOT", repo)
    monkeypatch.setattr(code_skew, "_boot_fingerprint", None)
    code_skew.record_boot_fingerprint()

    fence = _Fence(idle=True)
    unchanged = _Server()
    start_code_skew_watchdog(unchanged, update_probe=lambda: False, fence=fence,
                             poll_s=0.01, max_polls=4).join(timeout=5)
    assert unchanged.should_exit is False

    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "two"], check=True)
    moved = _Server()
    start_code_skew_watchdog(moved, update_probe=lambda: False, fence=fence,
                             poll_s=0.01, max_polls=4).join(timeout=5)
    assert moved.should_exit is True


def test_standalone_constants_and_repo_workspace_lease_probe(tmp_path):
    import json

    from hermes_cli.web_server_skew_exit import (
        DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE,
        STANDALONE_SKEW_POLL_S,
        _repo_workspace_lease_active,
    )
    from hermes_cli.workspace_lease import WorkspaceLeaseCoordinator

    assert DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE == 75
    assert STANDALONE_SKEW_POLL_S == 15.0

    lease_dir = tmp_path / "leases"
    assert _repo_workspace_lease_active(lease_dir) is False
    assert not lease_dir.exists()

    now_epoch = 1762732800.0
    coord = WorkspaceLeaseCoordinator(
        lease_dir=lease_dir,
        process_inspector=lambda pid: 100_000_000,
        clock=lambda: now_epoch,
    )

    # Non-overlapping or shared_session leases do not block repo:oss/hermes-agent reload.
    r_other = coord.acquire_workspace_lease(
        scopes=("repo:oss/crew",),
        mode="exclusive_cutover",
        holder="crew-cutover",
        holder_pid=1234,
        process_start_time_ns=100_000_000,
    )
    assert r_other.status == "ACQUIRED"
    assert _repo_workspace_lease_active(lease_dir, now=now_epoch) is False
    coord.release_workspace_lease(scopes=("repo:oss/crew",), fencing_tokens=r_other.fencing_tokens)

    r_shared = coord.acquire_workspace_lease(
        scopes=("profile:coder",),
        mode="shared_session",
        holder="coder-session",
        holder_pid=1234,
        process_start_time_ns=100_000_000,
    )
    assert r_shared.status == "ACQUIRED"
    assert _repo_workspace_lease_active(lease_dir, now=now_epoch) is False

    # Exclusive repo:oss/hermes-agent lease blocks reload while active, clears on expiry/release.
    r_repo = coord.acquire_workspace_lease(
        scopes=("repo:oss/hermes-agent",),
        mode="exclusive_cutover",
        holder="hermes-cutover",
        holder_pid=1234,
        process_start_time_ns=100_000_000,
    )
    assert r_repo.status == "ACQUIRED"
    assert _repo_workspace_lease_active(lease_dir, now=now_epoch) is True
    assert _repo_workspace_lease_active(lease_dir, now=now_epoch + 3600.0) is False

    coord.release_workspace_lease(
        scopes=("repo:oss/hermes-agent",),
        fencing_tokens=r_repo.fencing_tokens,
    )
    assert _repo_workspace_lease_active(lease_dir, now=now_epoch) is False

    # Wildcard repo:* exclusive lease also overlaps repo:oss/hermes-agent.
    r_wild = coord.acquire_workspace_lease(
        scopes=("repo:*",),
        mode="exclusive_cutover",
        holder="fleet-cutover",
        holder_pid=1234,
        process_start_time_ns=100_000_000,
    )
    assert r_wild.status == "ACQUIRED"
    assert _repo_workspace_lease_active(lease_dir, now=now_epoch) is True
    coord.release_workspace_lease(scopes=("repo:*",), fencing_tokens=r_wild.fencing_tokens)
    assert _repo_workspace_lease_active(lease_dir, now=now_epoch) is False

    # Active uncommitted journal tx for repo:oss/hermes-agent blocks reload.
    journal_path = lease_dir / "workspace_lease.journal.json"
    journal_path.write_text(
        json.dumps(
            {
                "schema": "hermes-workspace-lease-journal/v1",
                "active_tx": {
                    "tx_id": "tx_1",
                    "state": "PUBLISH_INTENT",
                    "scope": "repo:oss/hermes-agent",
                    "fencing_token": "repo:oss/hermes-agent:1:1",
                },
                "history": [],
            }
        ),
        encoding="utf-8",
    )
    assert _repo_workspace_lease_active(lease_dir, now=now_epoch) is True
    journal_path.unlink()

    # Corrupt ledger fails closed (True).
    (lease_dir / "workspace_leases.json").write_text("{corrupt-json", encoding="utf-8")
    assert _repo_workspace_lease_active(lease_dir, now=now_epoch) is True


def test_standalone_watchdog_debounces_defers_on_update_lease_and_busy_turn_then_commits(monkeypatch):
    from hermes_cli import web_server_idle_proof
    from hermes_cli.backend_retirement import RetirementFence

    monkeypatch.setenv("HERMES_DASHBOARD_SUPERVISED", "1")
    fence = RetirementFence()
    state = {"poll": 0, "update": False, "lease": False, "idle": False, "flip_lease_in_prepare": False}

    poll_schedule = {
        1: {"update": False, "lease": False, "idle": False, "flip_lease_in_prepare": False},
        2: {"update": True, "lease": False},
        3: {"update": False, "lease": True},
        4: {"update": False, "lease": True},
        5: {"update": False, "lease": False, "idle": False, "flip_lease_in_prepare": False},
        6: {"update": False, "lease": False, "idle": False, "flip_lease_in_prepare": False},
        7: {"update": False, "lease": False, "idle": True, "flip_lease_in_prepare": True},
    }
    default_step = {"update": False, "lease": False, "idle": True, "flip_lease_in_prepare": False}

    def _next_skew():
        state["poll"] += 1
        state.update(poll_schedule.get(state["poll"], default_step))
        return _SKEW

    def _idle_probe():
        if state["flip_lease_in_prepare"]:
            state["lease"] = True
        return {"idle": state["idle"]}

    monkeypatch.setattr(web_server_idle_proof, "idle_proof", _idle_probe)

    server = _Server()
    events: list[tuple[str, bool]] = []

    def _on_committed():
        # Must fire after fence.commit() succeeds and BEFORE server.should_exit is flipped True.
        events.append(("committed", server.should_exit))

    thread = start_code_skew_watchdog(
        server,
        skew_fn=_next_skew,
        update_probe=lambda: state["update"],
        lease_probe=lambda: state["lease"],
        fence=fence,
        poll_s=0.0,
        max_polls=8,
        standalone=True,
        on_committed=_on_committed,
    )
    thread.join(timeout=5)

    assert state["poll"] == 8
    assert fence.is_committed() is True
    assert server.should_exit is True
    assert events == [("committed", False)]


def test_standalone_watchdog_stays_dormant_when_unsupervised_or_commit_rejected(monkeypatch):
    monkeypatch.delenv("HERMES_DASHBOARD_SUPERVISED", raising=False)
    fence = _Fence(idle=True)
    server = _Server()
    called = []
    start_code_skew_watchdog(
        server,
        skew_fn=lambda: _SKEW,
        update_probe=lambda: False,
        lease_probe=lambda: False,
        fence=fence,
        poll_s=0.0,
        max_polls=4,
        standalone=True,
        on_committed=lambda: called.append(True),
    ).join(timeout=5)
    assert server.should_exit is False
    assert fence.committed is False
    assert called == []

    class _RejectCommitFence:
        def prepare(self):
            return {"ok": True, "idle": True, "token": "t"}

        def commit(self, token):
            return {"ok": False}

        def cancel(self, token):
            return {"ok": True}

    monkeypatch.setenv("HERMES_DASHBOARD_SUPERVISED", "1")
    reject_server = _Server()
    start_code_skew_watchdog(
        reject_server,
        skew_fn=lambda: _SKEW,
        update_probe=lambda: False,
        lease_probe=lambda: False,
        fence=_RejectCommitFence(),
        poll_s=0.0,
        max_polls=3,
        standalone=True,
        on_committed=lambda: called.append(True),
    ).join(timeout=5)
    assert reject_server.should_exit is False
    assert called == []


def test_arm_code_skew_watchdog_modes(monkeypatch):
    import hermes_cli.web_server as ws
    import hermes_cli.web_server_skew_exit as skew_mod

    calls: list[dict] = []

    def _fake_start(server, **kwargs):
        calls.append({"server": server, **kwargs})

    monkeypatch.setattr(skew_mod, "start_code_skew_watchdog", _fake_start)
    dummy_server = _Server()

    # 1. Supervised standalone non-headless dashboard -> standalone=True, poll_s=15.0, on_committed sets 75.
    monkeypatch.setenv("HERMES_DASHBOARD_SUPERVISED", "1")
    monkeypatch.setattr(ws, "is_desktop_owned_backend", lambda: False)
    monkeypatch.setattr(ws.app.state, "ssh_isolated_clients", None, raising=False)
    monkeypatch.setattr(ws.app.state, "exit_code", None, raising=False)
    ws._arm_code_skew_watchdog(dummy_server, headless=False)
    assert len(calls) == 1
    assert calls[0]["standalone"] is True
    assert calls[0]["poll_s"] == 15.0
    calls[0]["on_committed"]()
    assert ws.app.state.exit_code == 75

    # 2. Headless serve -> does not arm standalone dashboard watchdog.
    calls.clear()
    ws._arm_code_skew_watchdog(dummy_server, headless=True)
    assert calls == []

    # 3. Unsupervised standalone -> does not arm watchdog.
    monkeypatch.delenv("HERMES_DASHBOARD_SUPERVISED", raising=False)
    ws._arm_code_skew_watchdog(dummy_server, headless=False)
    assert calls == []

    # 4. Desktop-owned -> arms legacy watchdog without exit_code=75 callback.
    monkeypatch.setenv("HERMES_DASHBOARD_SUPERVISED", "1")
    monkeypatch.setattr(ws, "is_desktop_owned_backend", lambda: True)
    ws._arm_code_skew_watchdog(dummy_server, headless=False)
    assert len(calls) == 1
    assert "standalone" not in calls[0]

    # 5. SSH-isolated -> arms legacy watchdog without exit_code=75 callback.
    calls.clear()
    monkeypatch.setattr(ws, "is_desktop_owned_backend", lambda: False)
    monkeypatch.setattr(ws.app.state, "ssh_isolated_clients", set(), raising=False)
    ws._arm_code_skew_watchdog(dummy_server, headless=False)
    assert len(calls) == 1
    assert "standalone" not in calls[0]


def test_run_serve_post_shutdown_bridge_raises_system_exit_75_only_for_supervised_standalone(monkeypatch):
    import pytest

    import hermes_cli.web_server as ws

    class _DummyConfig:
        def get_loop_factory(self):
            return None

    async def _noop_serve():
        return None

    for platform_name in ("win32", "linux"):
        monkeypatch.setattr(ws.sys, "platform", platform_name)
        monkeypatch.setenv("HERMES_DASHBOARD_SUPERVISED", "1")
        monkeypatch.setattr(ws, "is_desktop_owned_backend", lambda: False)
        monkeypatch.setattr(ws.app.state, "ssh_isolated_clients", None, raising=False)
        monkeypatch.setattr(ws.app.state, "exit_code", 75, raising=False)

        with pytest.raises(SystemExit) as exc_info:
            ws._run_serve(_noop_serve, _DummyConfig(), "127.0.0.1", 9119, headless=False)
        assert exc_info.value.code == 75

    # Unsupervised -> clean return, no SystemExit(75).
    monkeypatch.delenv("HERMES_DASHBOARD_SUPERVISED", raising=False)
    ws.app.state.exit_code = 75
    assert ws._run_serve(_noop_serve, _DummyConfig(), "127.0.0.1", 9119, headless=False) is None

    # Desktop-owned -> clean return, no SystemExit(75).
    monkeypatch.setenv("HERMES_DASHBOARD_SUPERVISED", "1")
    monkeypatch.setattr(ws, "is_desktop_owned_backend", lambda: True)
    assert ws._run_serve(_noop_serve, _DummyConfig(), "127.0.0.1", 9119, headless=False) is None

    # SSH-isolated -> clean return, no SystemExit(75).
    monkeypatch.setattr(ws, "is_desktop_owned_backend", lambda: False)
    monkeypatch.setattr(ws.app.state, "ssh_isolated_clients", set(), raising=False)
    assert ws._run_serve(_noop_serve, _DummyConfig(), "127.0.0.1", 9119, headless=False) is None

    # exit_code unset -> clean return.
    monkeypatch.setattr(ws.app.state, "ssh_isolated_clients", None, raising=False)
    monkeypatch.setattr(ws.app.state, "exit_code", None, raising=False)
    assert ws._run_serve(_noop_serve, _DummyConfig(), "127.0.0.1", 9119, headless=False) is None

    # KeyboardInterrupt -> swallowed cleanly without synthesizing SystemExit(75).
    monkeypatch.setattr(ws.app.state, "exit_code", 75, raising=False)

    async def _ctrl_c_serve():
        raise KeyboardInterrupt

    assert ws._run_serve(_ctrl_c_serve, _DummyConfig(), "127.0.0.1", 9119, headless=False) is None

    # Unrelated exceptions propagate untouched.
    async def _boom_serve():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        ws._run_serve(_boom_serve, _DummyConfig(), "127.0.0.1", 9119, headless=False)
