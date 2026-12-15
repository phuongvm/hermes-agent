"""Tasks 3.3 & 3.5 — CI-3 Checkpoint binary/size caps, safe .worktrees orphan prune & worktree_ops allowlist."""
from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest


def test_ci3_checkpoint_default_excludes_and_1mb_cap_keep_binaries_and_oversize_out_of_index(
    tmp_path, monkeypatch
):
    """Excluded artifacts and files > 1 MB never enter the checkpoint git index under default settings."""
    import agent.checkpoints.manager as cm
    from agent.agent_init import init_agent
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))

    required_patterns = {
        "graphify-out/",
        "*.png",
        "*.gif",
        "*.jpg",
        "*.webp",
        "*.pack",
        "*.db",
        "*.db-*",
        "*.jsonl",
        ".archify/",
        "quarantine/",
    }
    missing = required_patterns - set(cm.DEFAULT_EXCLUDES)
    assert not missing, f"Missing required DEFAULT_EXCLUDES patterns: {sorted(missing)}"

    # Verify 1 MB default parity across CheckpointManager, config_defaults, and agent_init.
    mgr = cm.CheckpointManager(enabled=True)
    assert mgr.max_file_size_mb == 1
    assert DEFAULT_CONFIG["checkpoints"]["max_file_size_mb"] == 1
    sig = inspect.signature(init_agent)
    assert sig.parameters["checkpoint_max_file_size_mb"].default == 1

    workdir = tmp_path / "project"
    (workdir / "graphify-out").mkdir(parents=True)
    (workdir / "quarantine").mkdir(parents=True)
    (workdir / ".archify").mkdir(parents=True)

    # Excluded generated/binary/database/log artifacts
    (workdir / "graphify-out" / "graph.json").write_text('{"nodes": []}\n', encoding="utf-8")
    (workdir / "quarantine" / "a.pack").write_bytes(b"PACK\x00\x00\x00\x02")
    (workdir / ".archify" / "view.html").write_text("<html></html>\n", encoding="utf-8")
    (workdir / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (workdir / "anim.gif").write_bytes(b"GIF89a")
    (workdir / "photo.jpg").write_bytes(b"\xff\xd8\xff\xe0")
    (workdir / "hero.webp").write_bytes(b"RIFF0000WEBP")
    (workdir / "state.db").write_bytes(b"SQLite format 3\x00")
    (workdir / "state.db-wal").write_bytes(b"wal-frames")
    (workdir / "events.jsonl").write_text('{"event":"tick"}\n', encoding="utf-8")

    # 1.5 MB text file (> 1 MB default cap)
    (workdir / "oversize.txt").write_bytes(b"A" * int(1.5 * 1024 * 1024))

    # Valid 2 KB Python source file that MUST be snapshotted
    source_body = "def compute(x: int) -> int:\n    return x * 2\n" + ("# pad\n" * 300)
    (workdir / "app.py").write_text(source_body, encoding="utf-8")

    assert mgr.ensure_checkpoint(str(workdir), "ci3-test") is True

    checkpoints = mgr.list_checkpoints(str(workdir))
    assert len(checkpoints) == 1
    commit_sha = checkpoints[0]["hash"]

    store = cm._store_path()
    ok, tree_files_raw, err = cm._run_git(
        ["ls-tree", "-r", "--name-only", commit_sha],
        store,
        str(workdir),
    )
    assert ok, err
    tracked_files = [ln.strip() for ln in tree_files_raw.splitlines() if ln.strip()]
    assert tracked_files == ["app.py"], (
        f"Expected only ['app.py'] in checkpoint tree, got {tracked_files}"
    )


def test_ci3_safe_worktree_orphan_pruning_preserves_unmounted_and_non_worktree_projects(
    tmp_path, monkeypatch
):
    """auto_prune_from_config(delete_worktree_orphans=True) prunes deleted .worktrees/* with populated parent only."""
    import agent.checkpoints.maintenance as maint
    import agent.checkpoints.manager as cm

    hermes_home = tmp_path / "hermes_home"
    hermes_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    (hermes_home / "config.yaml").write_text(
        "checkpoints:\n"
        "  auto_prune: true\n"
        "  retention_days: 30\n"
        "  max_total_size_mb: 150\n"
        "  max_file_size_mb: 1\n"
        "  min_interval_hours: 24\n",
        encoding="utf-8",
    )

    mgr = cm.CheckpointManager(enabled=True)

    # 1. Deleted worktree whose .worktrees/ parent exists and is non-empty -> MUST BE PRUNED.
    wt_root = tmp_path / "workspaces" / ".worktrees"
    wt_old = wt_root / "wt-old"
    wt_active = wt_root / "wt-active"
    wt_old.mkdir(parents=True)
    wt_active.mkdir(parents=True)
    (wt_old / "main.py").write_text("x = 1\n", encoding="utf-8")
    (wt_active / "main.py").write_text("x = 2\n", encoding="utf-8")
    assert mgr.ensure_checkpoint(str(wt_old), "wt-old-snap") is True
    mgr.new_turn()
    assert mgr.ensure_checkpoint(str(wt_active), "wt-active-snap") is True

    # 2. Unmounted drive / missing parent -> MUST BE PRESERVED.
    unmounted_parent = tmp_path / "z_drive_unmounted" / "sub"
    unmounted_repo = unmounted_parent / "repo"
    unmounted_repo.mkdir(parents=True)
    (unmounted_repo / "main.py").write_text("y = 1\n", encoding="utf-8")
    mgr.new_turn()
    assert mgr.ensure_checkpoint(str(unmounted_repo), "unmounted-snap") is True

    # 3. Deleted worktree whose .worktrees/ parent is now completely empty -> MUST BE PRESERVED.
    empty_wt_parent = tmp_path / "detached_vol" / ".worktrees"
    wt_sole = empty_wt_parent / "wt-sole"
    wt_sole.mkdir(parents=True)
    (wt_sole / "main.py").write_text("z = 1\n", encoding="utf-8")
    mgr.new_turn()
    assert mgr.ensure_checkpoint(str(wt_sole), "wt-sole-snap") is True

    # 4. Regular non-.worktrees project whose dir vanished alongside a sibling -> MUST BE PRESERVED unattended.
    regular_parent = tmp_path / "projects"
    regular_gone = regular_parent / "regular-gone"
    regular_sibling = regular_parent / "regular-keep"
    regular_gone.mkdir(parents=True)
    regular_sibling.mkdir(parents=True)
    (regular_gone / "main.py").write_text("r = 1\n", encoding="utf-8")
    (regular_sibling / "main.py").write_text("r = 2\n", encoding="utf-8")
    mgr.new_turn()
    assert mgr.ensure_checkpoint(str(regular_gone), "regular-snap") is True

    # Simulate deletions / unmounts
    shutil.rmtree(wt_old)
    shutil.rmtree(tmp_path / "z_drive_unmounted")
    shutil.rmtree(wt_sole)
    shutil.rmtree(regular_gone)

    out = maint.auto_prune_from_config()
    assert out.get("skipped") is False, out
    res = out["result"]
    assert res["deleted_orphan"] == 1, res

    status = maint.store_status()
    remaining_workdirs = {Path(p["workdir"]).resolve() for p in status["projects"]}
    assert wt_old.resolve() not in remaining_workdirs
    assert wt_active.resolve() in remaining_workdirs
    assert unmounted_repo.resolve() in remaining_workdirs
    assert wt_sole.resolve() in remaining_workdirs
    assert regular_gone.resolve() in remaining_workdirs


def _git(args: list[str], cwd: Path) -> str:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"git {args} failed: {res.stderr}"
    return res.stdout.strip()


def test_tr1_worktree_ops_allowlist_and_48h_wt_classification(tmp_path, monkeypatch):
    """worktree_ops classifies stale >48h merged wt-* for reaping while honoring manifest allowlist, dirty, unmerged, young, and active mounts."""
    from hermes_cli import worktree_ops

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_home"))

    # Tier hours contract: hermes-*/subagent-* -> 24h, wt-* -> 48h, other named -> 72h.
    assert worktree_ops.prune_tier_hours("hermes-1234", 24) == 24
    assert worktree_ops.prune_tier_hours("subagent-5678", 24) == 24
    assert worktree_ops.prune_tier_hours("wt-old", 24) == 48
    assert worktree_ops.prune_tier_hours("salvage-custom", 24) == 72

    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(["init", "--bare", "-b", "main"], origin)

    repo = tmp_path / "repo"
    _git(["clone", str(origin), str(repo)], tmp_path)
    _git(["config", "core.autocrlf", "false"], repo)
    (repo / ".gitignore").write_bytes(b".worktrees/\n")
    (repo / "README.md").write_bytes(b"hello\n")
    _git(["add", "."], repo)
    _git(["commit", "-m", "init"], repo)
    _git(["push", "origin", "main"], repo)
    _git(["remote", "set-head", "origin", "main"], repo)

    wts = repo / ".worktrees"
    wts.mkdir()

    def _mk_wt(name: str, *, age_hours: float, dirty: bool = False, unmerged: bool = False) -> Path:
        p = wts / name
        _git(["worktree", "add", str(p), "-b", f"fix/{name}", "HEAD"], repo)
        if unmerged:
            (p / "feature.py").write_text("x = 42\n", encoding="utf-8")
            _git(["add", "feature.py"], p)
            _git(["commit", "-m", "wip unmerged"], p)
        if dirty:
            (p / "dirty.txt").write_text("wip\n", encoding="utf-8")
        ts = time.time() - (age_hours * 3600.0)
        os.utime(p, (ts, ts))
        return p

    wt_old = _mk_wt("wt-old", age_hours=54.0)
    wt_wip = _mk_wt("wt-wip", age_hours=60.0, dirty=True)
    wt_unmerged = _mk_wt("wt-unmerged", age_hours=60.0, unmerged=True)
    wt_allowlisted = _mk_wt("wt-hermes-sync-daily", age_hours=120.0)
    wt_new = _mk_wt("wt-new", age_hours=20.0)
    wt_docker = _mk_wt("wt-docker-mounted", age_hours=72.0)

    manifest_path = tmp_path / "cron-permanence-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "canonical_sync_worktrees": [str(wt_allowlisted)],
                "planned_scratch_dirs": [str(wts / "_cron-cwd" / "buzz")],
                "jobs": [],
            }
        ),
        encoding="utf-8",
    )

    decisions = worktree_ops.classify_stale_worktrees(
        str(repo),
        max_age_hours=24.0,
        wt_max_age_hours=48.0,
        manifest_path=manifest_path,
        active_paths={str(wt_docker)},
    )
    by_name = {d["name"]: d for d in decisions}

    assert by_name["wt-old"]["action"] == "reap", by_name["wt-old"]
    assert by_name["wt-wip"]["action"] == "skip-dirty", by_name["wt-wip"]
    assert by_name["wt-unmerged"]["action"] == "skip-unmerged", by_name["wt-unmerged"]
    assert by_name["wt-hermes-sync-daily"]["action"] == "skip-allowlisted", by_name["wt-hermes-sync-daily"]
    assert by_name["wt-new"]["action"] == "skip-young", by_name["wt-new"]
    assert by_name["wt-docker-mounted"]["action"] == "skip-active", by_name["wt-docker-mounted"]

    # _prune_candidates must also exclude allowlisted entries when allowlist is passed.
    allowlist = worktree_ops.load_worktree_allowlist(manifest_path)
    cand_names = {
        entry.name
        for entry, _m, _f in worktree_ops._prune_candidates(
            wts, 24, time.time(), pins={}, allowlist=allowlist
        )
    }
    assert "wt-hermes-sync-daily" not in cand_names
    assert "wt-new" not in cand_names
    assert "wt-old" in cand_names
    assert wt_old.exists()  # classification is strictly read-only
