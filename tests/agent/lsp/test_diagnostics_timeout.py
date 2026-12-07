"""Regression tests for ``hermes:lint:lsp:diagnostics-timeout`` (Astral ``ty`` pull diagnostics & scope).

Covers the root-cause seams behind ``lsp[ty] fresh diagnostics timed out``:
1. Ephemeral ``<HERMES_HOME>/cache/scratch`` files inside an enclosing git monorepo must not gate in
   the outer superproject or spawn a repo-wide language server, while real git repositories cloned
   inside scratch and nested sibling worktrees under an outer ``cwd`` resolve to their own ``.git``.
2. Pull-only LSP 3.17 servers (``ty`` emits zero ``publishDiagnostics`` notifications and answers
   ``textDocument/diagnostic`` only after cold indexing) must get the caller's full ``wait_timeout`` /
   ``warmup_timeout`` budget rather than being cancelled at ``DIAGNOSTICS_REQUEST_TIMEOUT`` (3s), must
   retry transient ``ServerCancelled`` (-32802, ``retriggerRequest: True``), and must treat
   ``{"kind": "unchanged"}`` pull reports as fresh.
3. Attaching a cold workspace folder to an already-running ``multi_root`` client must still use
   ``warmup_timeout`` until that folder is attached.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

from agent.lsp import client as client_mod
from agent.lsp import eventlog
from agent.lsp.client import LSPClient
from agent.lsp.manager import LSPService, _client_key
from agent.lsp.servers import SERVERS, ServerContext, ServerDef, SpawnSpec
from agent.lsp.workspace import clear_cache, resolve_workspace_for_file

MOCK_SERVER = str(Path(__file__).parent / "_mock_lsp_server.py")


@pytest.fixture(autouse=True)
def _reset_lsp_caches():
    clear_cache()
    eventlog.reset_announce_caches()
    yield
    clear_cache()
    eventlog.reset_announce_caches()


def _install_pull_only_ty(monkeypatch, *, pull_delay: float = 0.0, cancel_count: int = 0, unchanged: bool = False):
    """Install the pull-only mock server as ``ty`` in the active registry."""
    saved = list(SERVERS)

    def _spawn(root: str, ctx: ServerContext) -> SpawnSpec:
        return SpawnSpec(
            command=[sys.executable, MOCK_SERVER],
            workspace_root=root,
            cwd=root,
            env={
                "MOCK_LSP_SCRIPT": "pull_only",
                "MOCK_LSP_PULL_DELAY": str(pull_delay),
                "MOCK_LSP_SERVER_CANCEL_COUNT": str(cancel_count),
                "MOCK_LSP_PULL_UNCHANGED": "1" if unchanged else "0",
            },
        )

    mock_ty = ServerDef(
        server_id="ty",
        extensions=(".py", ".pyi"),
        resolve_root=lambda _fp, ws: ws,
        build_spawn=_spawn,
        multi_root=True,
        description="mock pull-only ty",
    )
    SERVERS[:] = [mock_ty, *[s for s in saved if s.server_id != "ty"]]
    yield
    SERVERS[:] = saved


def test_hermes_scratch_inside_enclosing_git_monorepo_is_gated_out(tmp_path: Path, monkeypatch):
    """Scratch files under ``<HERMES_HOME>/cache/scratch`` (including when a routed profile is active
    under ``<root>/profiles/<role>``) must not inherit an enclosing monorepo's ``.git``, while a real
    git repo cloned inside scratch and non-cache tracked files still resolve cleanly."""
    monorepo = tmp_path / "workspaces"
    (monorepo / ".git").mkdir(parents=True)
    hermes_root = monorepo / "_config" / "agent4070" / "hermes"
    scratch_script = hermes_root / "cache" / "scratch" / "pending_review_20261207.py"
    scratch_script.parent.mkdir(parents=True)
    (hermes_root / "config.yaml").write_text("lsp:\n  enabled: true\n", encoding="utf-8")
    scratch_script.write_text("x = 1\n", encoding="utf-8")

    tracked_script = hermes_root / "scripts" / "cron_manifest.py"
    tracked_script.parent.mkdir(parents=True)
    tracked_script.write_text("x = 1\n", encoding="utf-8")

    cloned_in_scratch = hermes_root / "cache" / "scratch" / "cloned_repo"
    (cloned_in_scratch / ".git").mkdir(parents=True)
    cloned_file = cloned_in_scratch / "app.py"
    cloned_file.write_text("x = 1\n", encoding="utf-8")

    # Case 1: direct HERMES_HOME at hermes_root, even with cwd at the enclosing monorepo.
    monkeypatch.setenv("HERMES_HOME", str(hermes_root))
    monkeypatch.chdir(str(monorepo))
    assert resolve_workspace_for_file(str(scratch_script)) == (None, False)
    assert resolve_workspace_for_file(str(tracked_script)) == (str(monorepo), True)
    assert resolve_workspace_for_file(str(cloned_file)) == (str(cloned_in_scratch), True)

    # Case 2: routed profile active (<hermes_root>/profiles/leader) writing to root's cache/scratch.
    leader_home = hermes_root / "profiles" / "leader"
    leader_home.mkdir(parents=True)
    (leader_home / "SOUL.md").write_text("leader\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(leader_home))
    clear_cache()
    assert resolve_workspace_for_file(str(scratch_script)) == (None, False)

    svc = LSPService(enabled=True, wait_mode="document", wait_timeout=1.0, install_strategy="manual")
    try:
        assert svc.enabled_for(str(scratch_script)) is False
    finally:
        svc.shutdown()


def test_nested_git_worktree_wins_over_enclosing_cwd_superproject(tmp_path: Path, monkeypatch):
    """When ``cwd`` sits in an outer git monorepo, a file inside a nested ``.worktrees/wt-*`` worktree
    must resolve to that inner worktree, never the enclosing superproject."""
    monorepo = tmp_path / "workspaces"
    (monorepo / ".git").mkdir(parents=True)
    wt = monorepo / ".worktrees" / "wt-hermes-sync"
    wt.mkdir(parents=True)
    (wt / ".git").write_text("gitdir: ../../oss/hermes-agent/.git/worktrees/wt-hermes-sync\n", encoding="utf-8")
    target = wt / "agent" / "subagents" / "spawn.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")

    monkeypatch.chdir(str(monorepo))
    assert resolve_workspace_for_file(str(target)) == (str(wt), True)


def test_pull_only_server_honors_wait_budget_beyond_default_request_timeout(
    tmp_path: Path, monkeypatch, caplog
):
    """A pull-only server (``ty``) indexing a cold worktree slower than ``DIAGNOSTICS_REQUEST_TIMEOUT``
    but faster than ``wait_timeout`` must deliver diagnostics with zero ``fresh diagnostics timed out``
    warnings instead of cancelling ``textDocument/diagnostic`` early and waiting for a non-existent push."""
    monkeypatch.setattr(client_mod, "DIAGNOSTICS_REQUEST_TIMEOUT", 0.12)
    gen = _install_pull_only_ty(monkeypatch, pull_delay=0.35)
    next(gen)
    repo = tmp_path / "wt-hermes"
    (repo / ".git").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 't'\n", encoding="utf-8")
    target = repo / "spawn.py"
    target.write_text("x = bad\n", encoding="utf-8")
    monkeypatch.chdir(str(repo))

    svc = LSPService(
        enabled=True, wait_mode="document", wait_timeout=0.9, install_strategy="manual",
        trusted_workspaces=[str(repo)],
    )
    try:
        with caplog.at_level(logging.WARNING, logger=eventlog.event_log.name):
            fut = svc.start_edit_check(str(target), pre_text="x = 1\n", post_text="x = bad\n", owner="s-ty")
            assert fut is not None
            result = fut.result(timeout=5.0)
        timeouts = [r.getMessage() for r in caplog.records if "timed out" in r.getMessage()]
        assert timeouts == [], f"unexpected timeout warning: {timeouts}"
        assert result.diagnostics is not None and len(result.diagnostics) == 1
        assert result.diagnostics[0]["code"] == "MOCK001"
    finally:
        svc.shutdown()
        try:
            next(gen)
        except StopIteration:
            pass


@pytest.mark.asyncio
async def test_pull_only_server_retries_server_cancelled_and_accepts_unchanged_report(
    tmp_path: Path, monkeypatch
):
    """LSP 3.17 ``ServerCancelled`` (-32802, ``retriggerRequest: True``) during cold indexing is retried,
    and a subsequent ``{"kind": "unchanged"}`` pull report marks the new document version fresh."""
    monkeypatch.setattr(client_mod, "RETRY_BASE_DELAY", 0.05)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    target = repo / "status.py"
    target.write_text("x = bad\n", encoding="utf-8")

    client = LSPClient(
        server_id="ty",
        workspace_root=str(repo),
        command=[sys.executable, MOCK_SERVER],
        cwd=str(repo),
        env={
            "MOCK_LSP_SCRIPT": "pull_only",
            "MOCK_LSP_SERVER_CANCEL_COUNT": "1",
            "MOCK_LSP_PULL_UNCHANGED": "1",
        },
    )
    try:
        await client.start()
        v0 = await client.open_file(str(target), language_id="python", text="x = bad\n")
        assert await client.wait_for_diagnostics(str(target), v0, timeout=0.9) is True
        assert [d["code"] for d in client.diagnostics_for(str(target), fresh_only=True)] == ["MOCK001"]

        v1 = await client.open_file(str(target), language_id="python", text="x = bad\n# comment\n")
        assert await client.wait_for_diagnostics(str(target), v1, timeout=0.9) is True
        assert [d["code"] for d in client.diagnostics_for(str(target), fresh_only=True)] == ["MOCK001"]
    finally:
        await client.shutdown()


def test_multi_root_unattached_cold_folder_receives_warmup_timeout(tmp_path: Path, monkeypatch, full_registry):
    """When a shared ``multi_root`` ``ty`` client is already running for ``repo_a``, the first check on
    a newly created trusted worktree ``repo_b`` (not yet in ``workspace_folders``) still gets
    ``warmup_timeout`` rather than the steady-state ``wait_timeout``."""
    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    for r in (repo_a, repo_b):
        (r / ".git").mkdir(parents=True)
        (r / "pyproject.toml").write_text("[project]\nname = 't'\n[tool.ty]\n", encoding="utf-8")
        (r / "mod.py").write_text("x = 1\n", encoding="utf-8")

    svc = LSPService(
        enabled=False, wait_mode="document", wait_timeout=1.0, warmup_timeout=25.0,
        install_strategy="manual", idle_timeout=0, trusted_workspaces=[str(repo_a), str(repo_b)],
    )

    class _SharedClient:
        server_id = "ty"
        workspace_root = str(repo_a)
        workspace_folders = [str(repo_a)]
        state = "running"
        is_running = True

    ty_srv = svc._server_for(str(repo_a / "mod.py"))
    assert ty_srv is not None and ty_srv.server_id == "ty"
    shared = _SharedClient()
    with svc._state_lock:
        svc._clients[_client_key(ty_srv, str(repo_a), True)] = shared  # type: ignore[assignment]

    assert svc._wait_budget(str(repo_a / "mod.py")) == 1.0
    assert svc._wait_budget(str(repo_b / "mod.py")) == 25.0
    shared.workspace_folders.append(str(repo_b))
    assert svc._wait_budget(str(repo_b / "mod.py")) == 1.0
