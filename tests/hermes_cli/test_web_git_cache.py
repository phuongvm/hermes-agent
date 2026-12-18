"""Behavioral tests for bounded thread-safe TTL caching and write invalidation in web_git."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import threading
from pathlib import Path

import pytest

from hermes_cli import web_git


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1_000.0}
    monkeypatch.setattr(web_git, "_clock", lambda: state["now"], raising=False)
    return state


@pytest.fixture(autouse=True)
def clear_web_git_cache():
    invalidate = getattr(web_git, "_invalidate_read_cache", None)
    if callable(invalidate):
        invalidate()
    yield
    invalidate = getattr(web_git, "_invalidate_read_cache", None)
    if callable(invalidate):
        invalidate()


@pytest.fixture
def git_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "Tester")
    (root / "a.txt").write_text("alpha\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def test_repo_status_ignores_dirty_submodule_but_reports_gitlink_change(git_repo, tmp_path, clock):
    parent = tmp_path / "parent"
    parent.mkdir()
    _git(parent, "init", "-q", "-b", "main")
    _git(parent, "-c", "protocol.file.allow=always", "submodule", "add", git_repo.as_posix(), "child")
    identity = ("-c", "user.name=Tester", "-c", "user.email=t@example.com")
    _git(parent, *identity, "commit", "-qm", "record gitlink")
    child = parent / "child"
    (child / "a.txt").write_text("dirty\n", encoding="utf-8")
    (child / "extra").touch()
    assert web_git.repo_status(str(parent)) == {
        "branch": "main", "defaultBranch": "main", "detached": False,
        "ahead": 0, "behind": 0, "staged": 0, "unstaged": 0, "untracked": 0,
        "conflicted": 0, "changed": 0, "added": 0, "removed": 0, "files": [],
    }
    nested = web_git.repo_status(str(child))
    assert nested is not None and nested["changed"] == 2
    _git(child, *identity, "commit", "-qam", "advance gitlink")
    clock["now"] += 6
    status = web_git.repo_status(str(parent))
    assert status is not None
    assert status["changed"] == status["unstaged"] == 1
    assert status["files"] == [{
        "path": "child", "staged": False, "unstaged": True, "untracked": False, "conflicted": False,
    }]


def test_repo_status_nested_subdirectory_uses_enclosing_checkout_gitmodules_and_stops_at_child_boundary(
    git_repo, tmp_path, clock, monkeypatch
):
    parent = tmp_path / "parent"
    parent.mkdir()
    _git(parent, "init", "-q", "-b", "main")
    _git(parent, "config", "core.autocrlf", "false")
    _git(parent, "-c", "protocol.file.allow=always", "submodule", "add", git_repo.as_posix(), "child")
    nested_dir = parent / "hermes_cli" / "web_routers"
    nested_dir.mkdir(parents=True)
    (nested_dir / "keep.py").write_text("x = 1\n", encoding="utf-8")
    identity = ("-c", "user.name=Tester", "-c", "user.email=t@example.com")
    _git(parent, "add", "-A")
    _git(parent, *identity, "commit", "-qm", "record gitlink and subdir")

    child = parent / "child"
    child_sub = child / "pkg"
    child_sub.mkdir()
    (child / "a.txt").write_text("dirty\n", encoding="utf-8")
    (child_sub / "extra.py").write_text("u1\nu2\n", encoding="utf-8")

    observed_status_flags: list[tuple[str, tuple[str, ...]]] = []
    observed_numstat_args: list[tuple[str, list[str]]] = []
    real_status_z = web_git._status_z
    real_numstat = web_git._numstat

    def spy_status_z(cwd, *extra, run=web_git._git):
        observed_status_flags.append((cwd, extra))
        return real_status_z(cwd, *extra, run=run)

    def spy_numstat(cwd, args):
        observed_numstat_args.append((cwd, list(args)))
        return real_numstat(cwd, args)

    monkeypatch.setattr(web_git, "_status_z", spy_status_z)
    monkeypatch.setattr(web_git, "_numstat", spy_numstat)

    # Nested directory inside parent checkout must discover parent/.gitmodules
    # and pass --ignore-submodules=dirty to both status and diff --numstat.
    nested_clean = web_git.repo_status(str(nested_dir))
    assert nested_clean == {
        "branch": "main", "defaultBranch": "main", "detached": False,
        "ahead": 0, "behind": 0, "staged": 0, "unstaged": 0, "untracked": 0,
        "conflicted": 0, "changed": 0, "added": 0, "removed": 0, "files": [],
    }
    assert observed_status_flags[-1] == (str(nested_dir), ("--branch", "--ignore-submodules=dirty"))
    assert observed_numstat_args[-1] == (str(nested_dir), ["--ignore-submodules=dirty", "HEAD"])

    # Subdirectory inside child submodule must stop at child/.git boundary (no .gitmodules there).
    child_status = web_git.repo_status(str(child_sub))
    assert child_status is not None and child_status["changed"] == 2
    assert observed_status_flags[-1] == (str(child_sub), ("--branch",))
    assert observed_numstat_args[-1] == (str(child_sub), ["HEAD"])

    # Advancing the gitlink + adding an untracked file under parent/hermes_cli must surface both
    # with accurate line insertions and all Desktop fields when polled from nested_dir.
    _git(child, "config", "core.autocrlf", "false")
    _git(child, "add", "-A")
    _git(child, *identity, "commit", "-qm", "advance child gitlink")
    (parent / "hermes_cli" / "new_mod.py").write_bytes(b"line1\nline2\nline3\n")
    clock["now"] += 6

    nested_dirty = web_git.repo_status(str(nested_dir))
    assert nested_dirty is not None
    assert nested_dirty["branch"] == "main"
    assert nested_dirty["defaultBranch"] == "main"
    assert nested_dirty["changed"] == 2
    assert nested_dirty["unstaged"] == 2
    assert nested_dirty["untracked"] == 1
    assert nested_dirty["added"] == 4  # 1 gitlink SHA update + 3 untracked lines
    assert nested_dirty["removed"] == 1
    assert {f["path"] for f in nested_dirty["files"]} == {"child", "hermes_cli/new_mod.py"}


def test_repo_status_caches_within_3s_ttl_isolates_mutations_and_expires(git_repo, clock, monkeypatch):
    calls = {"n": 0}
    real_status_z = web_git._status_z

    def counting_status_z(cwd, *extra, run=web_git._git):
        if run is web_git._git:
            calls["n"] += 1
        return real_status_z(cwd, *extra, run=run)

    monkeypatch.setattr(web_git, "_status_z", counting_status_z)

    first = web_git.repo_status(str(git_repo))
    assert first is not None and first["changed"] == 0
    assert calls["n"] == 1

    # Caller mutating the returned payload must not poison the cached snapshot.
    first["branch"] = "tampered"
    first["files"].append({"path": "ghost.txt"})

    (git_repo / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    clock["now"] += 2.99
    second = web_git.repo_status(str(git_repo))
    assert calls["n"] == 1
    assert second is not None
    assert second["branch"] == "main"
    assert second["files"] == []

    # At >= 3.0s TTL expiry, the next call re-probes git and sees the modification.
    clock["now"] += 0.02
    third = web_git.repo_status(str(git_repo))
    assert calls["n"] == 2
    assert third is not None and third["changed"] == 1


def test_review_pr_list_caches_normalized_keys_within_ttl_and_expires(tmp_path, clock, monkeypatch):
    repo_dir = tmp_path / "pr_repo"
    repo_dir.mkdir()
    gh_calls = {"n": 0}

    def fake_gh(cwd: str, args: list[str]) -> tuple[bool, str, str]:
        gh_calls["n"] += 1
        if args[:2] == ["repo", "view"]:
            return True, "org/widgets\n", ""
        if "b0:" not in args[-1]:
            return True, '{"data":{"repository":{}}}', ""
        payload = {
            "data": {
                "repository": {
                    "b0": {
                        "nodes": [
                            {
                                "number": 77,
                                "state": "OPEN",
                                "isDraft": False,
                                "isCrossRepository": False,
                                "title": f"PR call {gh_calls['n']}",
                                "url": "https://github.com/org/widgets/pull/77",
                                "headRefName": "feat/cache",
                            }
                        ]
                    }
                }
            }
        }
        return True, json.dumps(payload), ""

    monkeypatch.setattr(web_git, "_git_argv0_unusable", lambda *a, **kw: False)
    monkeypatch.setattr(web_git, "_gh", fake_gh)

    first = web_git.review_pr_list(str(repo_dir), ["feat/cache", "feat/cache"], [12, 12])
    assert first["ghReady"] is True and len(first["prs"]) == 1
    calls_after_first = gh_calls["n"]
    assert calls_after_first >= 2
    first["prs"].clear()

    clock["now"] += 2.5
    second = web_git.review_pr_list(str(repo_dir), ["feat/cache"], [12])
    assert gh_calls["n"] == calls_after_first
    assert len(second["prs"]) == 1 and second["prs"][0]["number"] == 77

    # Distinct branch list misses cache immediately.
    web_git.review_pr_list(str(repo_dir), ["feat/other"], None)
    calls_after_distinct = gh_calls["n"]
    assert calls_after_distinct > calls_after_first

    # After 3.0s TTL, original key re-queries gh.
    clock["now"] += 1.0
    refreshed = web_git.review_pr_list(str(repo_dir), ["feat/cache"], [12])
    assert gh_calls["n"] > calls_after_distinct
    assert refreshed["prs"][0]["title"] != "PR call 2"


def test_backend_read_snapshots_never_cross_profile_homes(tmp_path, monkeypatch):
    from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override

    def gh(cwd, args):
        return get_hermes_home().name == "alice", "org/repo", ""

    def status(cwd, *extra):
        return 0, f"# branch.head {get_hermes_home().name}\0"

    monkeypatch.setattr(web_git, "_git_argv0_unusable", lambda *a, **kw: False)
    monkeypatch.setattr(web_git, "_gh", gh)
    monkeypatch.setattr(web_git, "_status_z", status)
    monkeypatch.setattr(web_git, "_numstat", lambda *args: {})
    monkeypatch.setattr(web_git, "_default_branch_name", lambda cwd: "main")
    snapshots = []
    for name in ("alice", "bob", "alice"):
        token = set_hermes_home_override(tmp_path / name)
        try:
            rail = web_git.repo_status(str(tmp_path))
            assert rail is not None
            prs = web_git.review_pr_list(str(tmp_path), ["main"])
            snapshots.append((rail["branch"], prs["ghReady"]))
        finally:
            reset_hermes_home_override(token)
    assert snapshots == [("alice", True), ("bob", False), ("alice", True)]


def test_read_cache_is_bounded_to_64_entries(tmp_path, clock, monkeypatch):
    dirs = []
    for i in range(70):
        d = tmp_path / f"r-{i}"
        d.mkdir()
        dirs.append(str(d))

    probed: list[str] = []

    def fake_status_z(cwd, *extra, run=web_git._git):
        probed.append(cwd)
        return 1, ""  # non-repo directory result (None), still cached as a directory read

    monkeypatch.setattr(web_git, "_status_z", fake_status_z)

    for d in dirs:
        assert web_git.repo_status(d) is None
    assert len(probed) == 70

    probed.clear()
    # Latest 64 entries (indices 6..69) remain cached within TTL.
    for d in dirs[6:]:
        assert web_git.repo_status(d) is None
    assert probed == []

    # Oldest 6 entries (indices 0..5) were evicted once size exceeded 64.
    for d in dirs[:6]:
        assert web_git.repo_status(d) is None
    assert len(probed) == 6


@pytest.mark.parametrize(
    "mutator_name",
    [
        "review_stage",
        "review_unstage",
        "review_revert",
        "review_commit",
        "review_push",
        "review_create_pr",
        "worktree_add",
        "worktree_remove",
        "branch_switch",
    ],
)
def test_every_mutating_op_invalidates_cached_reads(tmp_path, clock, monkeypatch, mutator_name):
    repo_dir = tmp_path / "mut_repo"
    repo_dir.mkdir()
    status_probes = {"n": 0}
    gh_probes = {"n": 0}

    def fake_status_z(cwd, *extra, run=web_git._git):
        if run is web_git._git:
            status_probes["n"] += 1
            return 0, "# branch.head main\0"
        return 0, "1 M. N... 100644 100644 100644 aa bb a.txt\0"

    def fake_gh(cwd: str, args: list[str]) -> tuple[bool, str, str]:
        if args[:2] == ["pr", "create"]:
            return True, "https://github.com/org/repo/pull/9\n", ""
        gh_probes["n"] += 1
        if args[:2] == ["repo", "view"]:
            return True, "org/repo\n", ""
        return True, '{"data":{"repository":{}}}', ""

    monkeypatch.setattr(web_git, "_git_argv0_unusable", lambda *a, **kw: False)
    monkeypatch.setattr(web_git, "_status_z", fake_status_z)
    monkeypatch.setattr(web_git, "_numstat", lambda *a, **kw: {})
    monkeypatch.setattr(web_git, "_default_branch_name", lambda *a, **kw: "main")
    monkeypatch.setattr(web_git, "_gh", fake_gh)
    monkeypatch.setattr(web_git, "_git_ok", lambda *a, **kw: None)
    monkeypatch.setattr(web_git, "_git_write", lambda *a, **kw: (0, "", ""))
    monkeypatch.setattr(web_git, "_review_push", lambda *a, **kw: None)
    monkeypatch.setattr(web_git, "_ensure_repo", lambda *a, **kw: None)
    monkeypatch.setattr(web_git, "_main_root", lambda cwd: cwd)
    monkeypatch.setattr(
        web_git,
        "_review_commit_env",
        lambda cwd: {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e"},
    )
    monkeypatch.setattr(
        web_git,
        "_run",
        lambda argv, cwd, timeout, env: subprocess.CompletedProcess(argv, 0, "", ""),
    )

    cwd = str(repo_dir)
    assert web_git.repo_status(cwd) is not None
    assert web_git.review_pr_list(cwd, ["main"]) == {"ghReady": True, "prs": []}
    assert status_probes["n"] == 1
    gh_before = gh_probes["n"]

    # Confirm both are cached before mutation.
    assert web_git.repo_status(cwd) is not None
    assert web_git.review_pr_list(cwd, ["main"]) == {"ghReady": True, "prs": []}
    assert status_probes["n"] == 1
    assert gh_probes["n"] == gh_before

    dispatch = {
        "review_stage": lambda: web_git.review_stage(cwd, "a.txt"),
        "review_unstage": lambda: web_git.review_unstage(cwd, "a.txt"),
        "review_revert": lambda: web_git.review_revert(cwd, "a.txt"),
        "review_commit": lambda: web_git.review_commit(cwd, "msg", False),
        "review_push": lambda: web_git.review_push(cwd),
        "review_create_pr": lambda: web_git.review_create_pr(cwd),
        "worktree_add": lambda: web_git.worktree_add(cwd, {"name": "wt", "branch": "feat/wt"}),
        "worktree_remove": lambda: web_git.worktree_remove(cwd, str(tmp_path / "wt"), True),
        "branch_switch": lambda: web_git.branch_switch(cwd, "main"),
    }
    dispatch[mutator_name]()

    # Immediately (same monotonic timestamp, well inside 3.0s TTL), both reads re-probe.
    assert web_git.repo_status(cwd) is not None
    assert web_git.review_pr_list(cwd, ["main"]) == {"ghReady": True, "prs": []}
    assert status_probes["n"] == 2
    assert gh_probes["n"] > gh_before


def test_inflight_stale_read_does_not_repopulate_cache_after_concurrent_mutation(tmp_path, clock, monkeypatch):
    repo_dir = tmp_path / "race_repo"
    repo_dir.mkdir()
    cwd = str(repo_dir)

    entered = threading.Event()
    release = threading.Event()
    state = {"branch": "stale-branch", "calls": 0}

    def staged_status_z(_cwd, *extra, run=web_git._git):
        state["calls"] += 1
        snap = state["branch"]
        if state["calls"] == 1:
            entered.set()
            assert release.wait(timeout=5)
        return 0, f"# branch.head {snap}\0"

    monkeypatch.setattr(web_git, "_status_z", staged_status_z)
    monkeypatch.setattr(web_git, "_numstat", lambda *a, **kw: {})
    monkeypatch.setattr(web_git, "_default_branch_name", lambda *a, **kw: "main")
    monkeypatch.setattr(web_git, "_git_ok", lambda *a, **kw: None)

    with ThreadPoolExecutor(max_workers=4) as pool:
        inflight = pool.submit(web_git.repo_status, cwd)
        assert entered.wait(timeout=5)

        # While the read is in flight, a branch switch mutates state and invalidates the cache.
        state["branch"] = "fresh-branch"
        web_git.branch_switch(cwd, "fresh-branch")
        release.set()
        assert inflight.result(timeout=5)["branch"] == "stale-branch"

        # Subsequent read within TTL must NOT see the stale in-flight snapshot cached,
        # and must populate the cache with the fresh post-mutation snapshot.
        after = web_git.repo_status(cwd)
        after_cached = web_git.repo_status(cwd)
        assert after is not None and after["branch"] == "fresh-branch"
        assert after_cached is not None and after_cached["branch"] == "fresh-branch"
        assert state["calls"] == 2
