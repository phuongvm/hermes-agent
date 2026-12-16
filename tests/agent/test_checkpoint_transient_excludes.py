"""Regression tests for P-04a: CheckpointManager excludes transient monorepo
worktrees and pytest/ACP scratch directories (.worktrees/, pytest-of-*/, .pytest_tmp/,
acp-tmp/, .pytest_cache/) during staging, file counting, diffing, and restore,
while still capturing legitimate project files with similar prefixes.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import agent.checkpoints.manager as cm


def _init_nested_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    for args in (
        ["init", "-q"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@example.invalid"],
    ):
        subprocess.run(
            ["git", *args], cwd=repo_dir, env=env, check=True, capture_output=True
        )
    (repo_dir / "embedded.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-qm", "seed"],
        cwd=repo_dir,
        env=env,
        check=True,
        capture_output=True,
    )


def test_monorepo_transient_worktrees_and_pytest_dirs_excluded_from_checkpoint(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))

    workdir = tmp_path / "monorepo"
    workdir.mkdir(parents=True)

    # Transient trees containing nested .git repositories and scratch files:
    _init_nested_git_repo(workdir / ".worktrees" / "wt-active")
    _init_nested_git_repo(
        workdir / "pytest-of-testuser" / "pytest-12" / "test_promo0" / "candidate_repo"
    )
    _init_nested_git_repo(
        workdir / "t_20dea317" / "acp-tmp" / "worktrees" / "wt-transient"
    )
    _init_nested_git_repo(workdir / ".pytest_tmp" / "run-1" / "repo")
    (workdir / ".pytest_cache" / "v" / "cache").mkdir(parents=True)
    (workdir / ".pytest_cache" / "v" / "cache" / "lastfailed").write_text(
        "{}\n", encoding="utf-8"
    )
    (workdir / "pytest-of-testuser" / "scratch.txt").write_text(
        "ephemeral\n", encoding="utf-8"
    )
    (workdir / "t_20dea317" / "acp-tmp" / "ephemeral.txt").write_text(
        "ephemeral\n", encoding="utf-8"
    )

    # Legitimate project source files (including names containing 'pytest' / 'acp') MUST be captured:
    (workdir / "src" / "acp_client").mkdir(parents=True)
    (workdir / "src" / "acp_client" / "handler.py").write_text(
        "def handle():\n    return 'v1'\n", encoding="utf-8"
    )
    (workdir / "tests" / "pytest_plugins").mkdir(parents=True)
    (workdir / "tests" / "pytest_plugins" / "helpers.py").write_text(
        "HELPER = True\n", encoding="utf-8"
    )

    # File-count preflight must ignore all transient trees and count only the 2 real project files.
    assert cm._dir_file_count(str(workdir)) == 2

    mgr = cm.CheckpointManager(enabled=True)
    assert mgr.ensure_checkpoint(str(workdir), "monorepo-baseline") is True

    checkpoints = mgr.list_checkpoints(str(workdir))
    assert len(checkpoints) == 1
    # Must NOT carry '[nested git repos not captured: ...]' from transient dirs.
    assert checkpoints[0]["reason"] == "monorepo-baseline"
    commit_sha = checkpoints[0]["hash"]

    store = cm._store_path()
    ok, tree_raw, err = cm._run_git(
        ["ls-tree", "-r", "-z", commit_sha], store, str(workdir)
    )
    assert ok, err
    assert "160000 commit " not in tree_raw

    ok_names, names_raw, err = cm._run_git(
        ["ls-tree", "-r", "--name-only", commit_sha], store, str(workdir)
    )
    assert ok_names, err
    tracked = sorted(ln.strip() for ln in names_raw.splitlines() if ln.strip())
    assert tracked == [
        "src/acp_client/handler.py",
        "tests/pytest_plugins/helpers.py",
    ]

    # Simulate an older store/info/exclude lacking the new transient excludes before calling diff(),
    # and mutate both a real file and transient dirs: diff() must refresh excludes and stay clean.
    exclude_file = store / "info" / "exclude"
    exclude_file.write_text(".git/\n.worktrees/\n", encoding="utf-8")
    (workdir / "src" / "acp_client" / "handler.py").write_text(
        "def handle():\n    return 'v2'\n", encoding="utf-8"
    )
    (workdir / "pytest-of-testuser" / "new_temp.txt").write_text(
        "temp\n", encoding="utf-8"
    )

    diff_res = mgr.diff(str(workdir), commit_sha)
    assert diff_res["success"] is True, diff_res
    assert "src/acp_client/handler.py" in diff_res["diff"]
    assert "pytest-of-testuser" not in diff_res["diff"]
    assert "acp-tmp" not in diff_res["diff"]

    # Full rollback succeeds cleanly (not blocked by transient embedded git repos).
    restore_res = mgr.restore(str(workdir), commit_sha)
    assert restore_res["success"] is True, restore_res
    assert (
        workdir / "src" / "acp_client" / "handler.py"
    ).read_text(encoding="utf-8") == "def handle():\n    return 'v1'\n"
