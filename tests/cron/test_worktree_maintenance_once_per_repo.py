"""Worktree maintenance must not multiply whole-``.worktrees/`` disk walks.

A multiplexed gateway ticks cron once per served profile, and every profile resolves the hermes
checkout; each prune pass ends in a footprint probe that used to ``du`` the entire ``.worktrees/``
(millions of node_modules inodes) even when the tree count alone decided the warning.
"""

import json
import logging
import os
import stat
import subprocess

import pytest


def _git_repo(path):
    path.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main", str(path)], check=True,
                   capture_output=True, timeout=15)
    (path / ".worktrees").mkdir()
    return path


def test_profiles_sharing_a_repo_prune_it_once_per_interval(tmp_path, monkeypatch):
    import cron.scheduler as sched
    from hermes_cli import worktree_ops
    from hermes_cli.worktree_registry import record_worktree_repo
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    shared = _git_repo(tmp_path / "shared")
    private = _git_repo(tmp_path / "private")
    homes = {name: tmp_path / name for name in ("default", "ops", "lab")}
    for name, home in homes.items():
        home.mkdir()
        token = set_hermes_home_override(home)
        try:
            record_worktree_repo(shared)
            if name == "lab":
                record_worktree_repo(private)
        finally:
            reset_hermes_home_override(token)

    pruned = []
    monkeypatch.setattr(worktree_ops, "_prune_stale_worktrees", lambda repo: pruned.append(repo))
    monkeypatch.setattr(sched, "_last_worktree_maintenance_at", None)
    from cron import scheduler_worktree_maintenance as claims
    monkeypatch.setattr(claims, "_last_worktree_prune_at", {})

    class _InlineThread:
        def __init__(self, target, args=(), **_kw):
            self._run = lambda: target(*args)

        def start(self):
            self._run()

    monkeypatch.setattr(sched.threading, "Thread", _InlineThread)

    for home in homes.values():  # one multiplexed tick: each served profile in its own scope
        token = set_hermes_home_override(home)
        try:
            sched._maybe_run_worktree_maintenance()
        finally:
            reset_hermes_home_override(token)

    ours = [os.path.realpath(r) for r in pruned if os.path.realpath(r) in
            {os.path.realpath(shared), os.path.realpath(private)}]
    assert sorted(ours) == sorted([os.path.realpath(shared), os.path.realpath(private)])


@pytest.mark.platforms("posix")
def test_footprint_warning_sizes_the_tree_only_when_the_count_does_not_decide(
        tmp_path, monkeypatch, caplog):
    from hermes_cli import worktree_ops

    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    du_log = tmp_path / "du.log"
    du = shim_dir / "du"
    du.write_text(f'#!/bin/sh\necho "$@" >> "{du_log}"\necho "6000\t$2"\n')
    du.chmod(du.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")

    crowded = _git_repo(tmp_path / "crowded")
    for i in range(10):
        (crowded / ".worktrees" / f"lane-{i}").mkdir()
    sparse = _git_repo(tmp_path / "sparse")
    for i in range(2):
        (sparse / ".worktrees" / f"lane-{i}").mkdir()

    with caplog.at_level(logging.WARNING, logger=worktree_ops.logger.name):
        worktree_ops._warn_worktree_footprint(str(crowded))
        assert not du_log.exists(), "the count alone decides: no walk of .worktrees/"
        assert "holds 10 tree(s)" in caplog.text

        caplog.clear()
        worktree_ops._warn_worktree_footprint(str(sparse))
    assert du_log.read_text().count("-sm") == 1
    assert "holds 2 tree(s) (5.9GB)" in caplog.text


def test_footprint_excludes_foreign_allowlisted_and_kanban_trees(tmp_path, monkeypatch, caplog):
    from hermes_cli import worktree_gc, worktree_ops

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }

    def _commit_empty(repo):
        subprocess.run(
            ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "init"],
            check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=15, env=git_env,
        )

    host = _git_repo(tmp_path / "host")
    _commit_empty(host)
    wt_dir = host / ".worktrees"

    # 1. Two real linked worktrees owned by `host`
    owned_a = wt_dir / "wt-feature-a"
    owned_b = wt_dir / "wt-feature-b"
    for target in (owned_a, owned_b):
        subprocess.run(
            ["git", "-C", str(host), "worktree", "add", "--detach", str(target)],
            check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=15,
        )

    # 2. Eight foreign repositories / submodule-style & sibling linked worktrees sharing `host/.worktrees`
    foreign_repo = _git_repo(tmp_path / "foreign-sub")
    _commit_empty(foreign_repo)
    for i in range(6):
        subprocess.run(
            ["git", "-C", str(foreign_repo), "worktree", "add", "--detach", str(wt_dir / f"wt-foreign-{i}")],
            check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=15,
        )
    # Simulated superproject `.git/modules/sub` worktree admin layout
    sub_mod_dir = host / ".git" / "modules" / "oss" / "subrepo"
    sub_mod_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "--bare", str(sub_mod_dir)], check=True, capture_output=True, timeout=15)
    sub_wt_admin = sub_mod_dir / "worktrees" / "wt-submod"
    sub_wt_admin.mkdir(parents=True)
    (sub_wt_admin / "commondir").write_text("../..\n", encoding="utf-8")
    sub_wt = wt_dir / "wt-submod"
    sub_wt.mkdir()
    (sub_wt / ".git").write_text(f"gitdir: {sub_wt_admin}\n", encoding="utf-8")
    # Plus a standalone mirror clone inside `.worktrees`
    _git_repo(wt_dir / "hermes-sync-mirror")

    # 3. Two permanent cron/watchdog directories allowlisted in cron-permanence-manifest.json
    allow_sync = wt_dir / "wt-hermes-sync-daily"
    allow_cron = wt_dir / "_cron-cwd"
    allow_sync.mkdir()
    (allow_cron / "buzz").mkdir(parents=True)
    manifest_dir = host / "ai_agents" / "hermes-agent" / "scripts"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "cron-permanence-manifest.json").write_text(
        json.dumps({
            "canonical_sync_worktrees": [str(allow_sync)],
            "planned_scratch_dirs": [str(allow_cron / "buzz")],
        }),
        encoding="utf-8",
    )

    # 4. Two Kanban GC-owned `t_<hex>` trees
    (wt_dir / "t_deadbeef").mkdir()
    (wt_dir / "t_cafebabe").mkdir()

    # Total directories in `.worktrees/` is 2 + 8 + 2 + 2 = 14 (>= 10),
    # yet only 2 belong to `host`'s own scratch footprint.
    du_calls = []
    owned_norms = {os.path.normcase(os.path.realpath(owned_a)), os.path.normcase(os.path.realpath(owned_b))}

    def fake_probe(cmd, timeout=30):
        du_calls.append(list(cmd))
        lines = []
        for target in cmd[2:]:
            size = 100 if os.path.normcase(os.path.realpath(target)) in owned_norms else 9000
            lines.append(f"{size}\t{target}")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="\n".join(lines) + "\n", stderr="")

    monkeypatch.setattr(worktree_gc, "bounded_probe_run", fake_probe)

    with caplog.at_level(logging.WARNING, logger=worktree_ops.logger.name):
        count, size_mb = worktree_gc.worktrees_summary(str(host), size_below_count=10)
        worktree_ops._warn_worktree_footprint(str(host))

    assert count == 2
    assert size_mb == 200
    assert caplog.text == ""
    assert len(du_calls) == 2
    assert du_calls[0][:2] == ["du", "-sm"]
    assert {os.path.normcase(os.path.realpath(p)) for p in du_calls[0][2:]} == owned_norms

    # Cross-platform check: >= 10 owned non-allowlisted trees short-circuits `du` and warns exact owned count.
    extra_owned = []
    for i in range(8):
        extra = wt_dir / f"wt-owned-extra-{i}"
        extra.mkdir()
        extra_owned.append(extra)
    du_calls.clear()
    with caplog.at_level(logging.WARNING, logger=worktree_ops.logger.name):
        assert worktree_gc.worktrees_summary(str(host), size_below_count=10) == (10, None)
        worktree_ops._warn_worktree_footprint(str(host))
    assert du_calls == []
    assert "holds 10 tree(s)" in caplog.text

    # When 0 owned scratch trees remain alongside the 12 excluded dirs, return (0, 0) with no `du` spawn.
    for extra in extra_owned:
        extra.rmdir()
    for target in (owned_a, owned_b):
        subprocess.run(
            ["git", "-C", str(host), "worktree", "remove", "--force", str(target)],
            check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=15,
        )
    du_calls.clear()
    assert worktree_gc.worktrees_summary(str(host), size_below_count=10) == (0, 0)
    assert du_calls == []
