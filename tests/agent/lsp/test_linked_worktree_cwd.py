"""Linked git worktrees must not become the OS working directory of LSP server subprocesses.

On Windows, every live process holds a kernel directory handle on its OS ``cwd`` for its entire
lifetime, causing ``git worktree remove`` to fail with ``Permission denied`` (exit 255) whenever a
language server (especially a long-lived ``multi_root=True`` server such as ``ty`` or ``pyright``)
was first spawned for a file inside an ephemeral linked worktree.  The LSP protocol announces the
worktree root via ``rootUri`` / ``rootPath`` / ``workspaceFolders``, so anchoring the subprocess OS
``cwd`` to the primary repository root keeps full worktree diagnostics while leaving zero OS
directory lock on the linked worktree.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from agent.lsp.manager import LSPService
from agent.lsp.servers import SERVERS, ServerContext, _server
from agent.lsp.workspace import clear_cache, resolve_spawn_cwd

MOCK_SERVER = str(Path(__file__).parent / "_mock_lsp_server.py")


@pytest.fixture(autouse=True)
def _clear_ws_cache():
    clear_cache()
    yield
    clear_cache()


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


@pytest.fixture
def repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _git("init", "-q", cwd=repo).returncode == 0
    assert _git("config", "user.email", "t@example.com", cwd=repo).returncode == 0
    assert _git("config", "user.name", "t", cwd=repo).returncode == 0
    (repo / "pyproject.toml").write_text("", encoding="utf-8")
    (repo / "discount.py").write_text("def apply_discount(p: int, o: int) -> int:\n    return p - o\n", encoding="utf-8")
    assert _git("add", "-A", cwd=repo).returncode == 0
    assert _git("commit", "-q", "-m", "init", cwd=repo).returncode == 0

    wt = tmp_path / "wt-scratch"
    assert _git("worktree", "add", "-q", "-b", "wt/scratch", str(wt), "HEAD", cwd=repo).returncode == 0
    return repo, wt


@pytest.fixture
def production_shaped_ty(full_registry):
    """Replace ``ty`` with a real ``_server(...)`` entry (using ``_simple_spawn`` / ``_make_spec``) driving the mock LSP binary."""
    idx = next(i for i, s in enumerate(SERVERS) if s.server_id == "ty")
    original = SERVERS[idx]
    SERVERS[idx] = _server(
        "ty",
        (".py", ".pyi"),
        "Mock Astral ty via production _simple_spawn",
        markers=["pyproject.toml"],
        which=(sys.executable,),
        args=(MOCK_SERVER,),
        multi_root=True,
    )
    yield SERVERS[idx]
    SERVERS[idx] = original


def test_linked_worktree_lsp_spawn_anchors_os_cwd_to_primary_repo_and_allows_worktree_remove(
    repo_with_worktree: tuple[Path, Path],
    production_shaped_ty,
    monkeypatch: pytest.MonkeyPatch,
):
    """Editing a file in a linked git worktree spawns the LSP server with OS ``cwd`` at the primary
    repo root (not the linked worktree), so ``git worktree remove --force`` succeeds cleanly on
    Windows even while the multi-root ``ty`` server process stays alive."""
    repo, wt = repo_with_worktree
    # Run from an unrelated cwd (like the :8642 gateway running from oss/hermes-agent while editing O:/workspaces/.worktrees/wt-*)
    outside = repo.parent / "gateway-cwd"
    outside.mkdir()
    monkeypatch.chdir(outside)

    svc = LSPService(
        enabled=True,
        wait_mode="document",
        wait_timeout=3.0,
        install_strategy="manual",
        env_overrides={"ty": {"MOCK_LSP_SCRIPT": "errors"}},
    )
    try:
        diags = svc.get_diagnostics_sync(str(wt / "discount.py"), delta=False)
        assert len(diags) == 1

        (client,) = svc._clients.values()
        assert client.is_running
        assert client.workspace_root == str(wt)
        assert client.workspace_folders == [str(wt)]
        assert Path(client._cwd).resolve() == repo.resolve()

        # Even while the multi-root ty server process is still alive, git worktree remove must succeed
        # and delete the scratch worktree directory cleanly (no WinError 32 / Permission denied).
        removed = _git("worktree", "remove", "--force", str(wt), cwd=repo)
        assert removed.returncode == 0, f"git worktree remove failed: {removed.stderr}"
        assert not wt.exists(), "linked worktree directory must be completely deleted while LSP server runs"
    finally:
        svc.shutdown()


def test_nested_project_inside_linked_worktree_still_anchors_os_cwd_outside_worktree(
    repo_with_worktree: tuple[Path, Path],
    production_shaped_ty,
):
    """A nested project marker (``wt/packages/app/pyproject.toml``) resolves ``workspace_root`` to
    the nested package while still anchoring ``SpawnSpec.cwd`` to the primary repository root."""
    repo, wt = repo_with_worktree
    nested = wt / "packages" / "app"
    nested.mkdir(parents=True)
    (nested / "pyproject.toml").write_text("", encoding="utf-8")
    target = nested / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")

    resolved_root = production_shaped_ty.resolve_root(str(target), str(wt))
    assert resolved_root == str(nested)

    spec = production_shaped_ty.build_spawn(resolved_root, ServerContext(workspace_root=resolved_root, install_strategy="manual"))
    assert spec is not None
    assert spec.workspace_root == str(nested)
    assert Path(spec.cwd).resolve() == repo.resolve()

    # Primary checkout nested project keeps its normal nested cwd unchanged.
    primary_nested = repo / "packages" / "app"
    primary_nested.mkdir(parents=True)
    (primary_nested / "pyproject.toml").write_text("", encoding="utf-8")
    primary_spec = production_shaped_ty.build_spawn(
        str(primary_nested),
        ServerContext(workspace_root=str(primary_nested), install_strategy="manual"),
    )
    assert primary_spec is not None
    assert Path(primary_spec.cwd).resolve() == primary_nested.resolve()


def test_resolve_spawn_cwd_handles_bare_repo_worktree_and_preserves_submodules(tmp_path: Path):
    """Linked worktree of a bare repo anchors to the bare common git dir; a submodule (``.git`` file
    pointing to ``.git/modules/<name>`` with no ``commondir``) keeps its own checkout ``cwd``."""
    bare = tmp_path / "origin.git"
    assert _git("init", "-q", "--bare", str(bare), cwd=tmp_path).returncode == 0
    seed = tmp_path / "seed"
    assert _git("clone", "-q", str(bare), str(seed), cwd=tmp_path).returncode == 0
    assert _git("config", "user.email", "t@example.com", cwd=seed).returncode == 0
    assert _git("config", "user.name", "t", cwd=seed).returncode == 0
    (seed / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert _git("add", "-A", cwd=seed).returncode == 0
    assert _git("commit", "-q", "-m", "init", cwd=seed).returncode == 0
    assert _git("push", "-q", "origin", "HEAD", cwd=seed).returncode == 0

    bare_wt = tmp_path / "bare-wt"
    assert _git("worktree", "add", "-q", "-b", "wt/bare", str(bare_wt), "HEAD", cwd=bare).returncode == 0
    assert Path(resolve_spawn_cwd(str(bare_wt))).resolve() == bare.resolve()

    # Submodule layout: .git file points into parent's .git/modules/sub without a commondir file.
    mod_git = seed / ".git" / "modules" / "sub"
    mod_git.mkdir(parents=True)
    sub = seed / "sub"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")
    clear_cache()
    assert Path(resolve_spawn_cwd(str(sub))).resolve() == sub.resolve()

