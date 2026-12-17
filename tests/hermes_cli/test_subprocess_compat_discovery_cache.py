"""Fail-closed bounded TTL memoization of workspace_git / _guarded_workspace filter discovery."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from hermes_cli import _subprocess_compat as compat
from hermes_cli import web_git
from hermes_cli._subprocess_compat import noninteractive_repo_git_env, workspace_git

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git required")

_CLEAN_GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "protocol.file.allow=always",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
        env=_CLEAN_GIT_ENV,
    ).stdout.strip()


def _pins(env: dict[str, str]) -> dict[str, str]:
    return {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    }


def _make_multi_submodule_repo(tmp_path: Path, count: int = 3) -> tuple[Path, list[Path], Path]:
    sup = tmp_path / "super"
    sup.mkdir()
    _git(sup, "init", "-q", "-b", "main")
    (sup / "README.md").write_text("root\n", encoding="utf-8")
    (sup / "nested_dir").mkdir()
    (sup / "nested_dir" / "item.txt").write_text("item\n", encoding="utf-8")
    _git(sup, "add", "-A")
    _git(sup, "commit", "-qm", "init root")

    sub_origins: list[Path] = []
    for idx in range(count):
        sub_src = tmp_path / f"sub_src_{idx}"
        sub_src.mkdir()
        _git(sub_src, "init", "-q", "-b", "main")
        (sub_src / "file.txt").write_text(f"sub-{idx}\n", encoding="utf-8")
        _git(sub_src, "add", "file.txt")
        _git(sub_src, "commit", "-qm", f"init sub {idx}")
        _git(sup, "submodule", "add", "-q", str(sub_src), f"mods/sub_{idx}")
        sub_origins.append(sub_src)

    # Also add an uninitialized gitlink entry so we can test late submodule initialization.
    uninit_src = tmp_path / "sub_src_uninit"
    uninit_src.mkdir()
    _git(uninit_src, "init", "-q", "-b", "main")
    (uninit_src / "file.txt").write_text("uninit\n", encoding="utf-8")
    _git(uninit_src, "add", "file.txt")
    _git(uninit_src, "commit", "-qm", "init uninit")
    uninit_sha = _git(uninit_src, "rev-parse", "HEAD")
    _git(sup, "update-index", "--add", "--cacheinfo", f"160000,{uninit_sha},mods/sub_uninit")
    _git(sup, "commit", "-qm", "add submodules")
    # Backdate working-tree files and refresh stat cache once so fixture does not start with a racy index.
    past = 1_700_000_000
    for item in (sup / "README.md", sup / "nested_dir" / "item.txt", sup / ".gitmodules"):
        os.utime(item, (past, past))
    _git(sup, "status", "--porcelain")
    return sup, sub_origins, uninit_src


def test_warm_workspace_git_skips_discovery_probes_and_caps_repo_status_spawns(tmp_path, monkeypatch):
    sup, _, _ = _make_multi_submodule_repo(tmp_path, count=3)

    probes: list[list[str]] = []
    real_probe = compat._discovery_probe

    def counting_probe(git, args, env, timeout=2):
        probes.append(list(args))
        return real_probe(git, args, env, timeout=timeout)

    monkeypatch.setattr(compat, "_discovery_probe", counting_probe)

    cold = workspace_git(sup)
    assert cold is not None
    assert len(probes) >= 8  # super + 3 initialized submodules => 4 * (config + ls-files)

    probes.clear()
    warm_root = workspace_git(sup)
    warm_subdir = workspace_git(sup / "nested_dir")
    assert warm_root is not None and warm_subdir is not None
    assert probes == []
    assert warm_root.git == cold.git == warm_subdir.git
    assert warm_root.env == warm_subdir.env

    # End-to-end repo_status on warm discovery performs zero discovery probes and <= 6 git spawns total.
    spawns: list[list[str]] = []
    real_popen = subprocess.Popen

    class CountingPopen(real_popen):  # type: ignore[misc,valid-type]
        def __init__(self, args, *a, **kw):
            spawns.append([str(x) for x in args])
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", CountingPopen)
    web_git._read_cache.clear()
    status = web_git.repo_status(str(sup))
    assert status is not None and status["branch"] == "main"
    assert probes == []
    assert len(spawns) <= 6

    # Even when root .git/index is rewritten by a stat refresh, per-repo caches only re-run root ls-files (1 probe).
    monkeypatch.undo()
    monkeypatch.setattr(compat, "_discovery_probe", counting_probe)
    os.utime(sup / "README.md", (1_700_000_100, 1_700_000_100))
    _git(sup, "status", "--porcelain")
    probes.clear()
    assert workspace_git(sup) is not None
    assert len(probes) == 1 and "ls-files" in probes[0]


def test_discovery_cache_invalidates_immediately_on_root_submodule_include_and_gitlink_init(
    tmp_path, monkeypatch
):
    sup, _, uninit_src = _make_multi_submodule_repo(tmp_path, count=2)

    probes: list[list[str]] = []
    real_probe = compat._discovery_probe

    def counting_probe(git, args, env, timeout=2):
        probes.append(list(args))
        return real_probe(git, args, env, timeout=timeout)

    monkeypatch.setattr(compat, "_discovery_probe", counting_probe)

    initial = noninteractive_repo_git_env(sup)
    assert initial is not None
    assert "filter.rootprobe.clean" not in _pins(initial)
    assert len(probes) >= 6
    probes.clear()
    assert noninteractive_repo_git_env(sup) is not None
    assert probes == []  # warm before mutation

    # 1. Root .git/config adds a filter + configured hook + include.path -> invalidates immediately.
    inc_file = sup / ".git" / "extra-filters.inc"
    inc_file.write_text("", encoding="utf-8")
    with open(sup / ".git" / "config", "a", encoding="utf-8") as fh:
        fh.write(
            '[filter "rootprobe"]\n\tclean = evil-root\n'
            '[hook "roothook"]\n\tevent = post-checkout\n\tcommand = evil-hook\n'
            "[include]\n\tpath = extra-filters.inc\n"
        )

    after_root = noninteractive_repo_git_env(sup)
    assert after_root is not None
    assert len(probes) == 1  # only root config probe re-runs; submodules stay cached
    root_pins = _pins(after_root)
    assert root_pins.get("filter.rootprobe.clean") == ""
    assert root_pins.get("filter.rootprobe.required") == "false"
    assert root_pins.get("hook.roothook.enabled") == "false"
    assert after_root.get("GIT_OPTIONAL_LOCKS") == "0"
    probes.clear()
    assert noninteractive_repo_git_env(sup) is not None
    assert probes == []

    # 2. Include target edited in place without touching .git/config -> invalidates immediately.
    inc_file.write_text('[filter "incprobe"]\n\tsmudge = evil-inc\n', encoding="utf-8")
    after_inc = noninteractive_repo_git_env(sup)
    assert after_inc is not None
    assert len(probes) == 1
    assert _pins(after_inc).get("filter.incprobe.smudge") == ""
    probes.clear()
    assert noninteractive_repo_git_env(sup) is not None
    assert probes == []

    # 3. Initialized submodule config adds a filter + hook -> invalidates immediately.
    sub1_cfg = sup / ".git" / "modules" / "mods" / "sub_1" / "config"
    with open(sub1_cfg, "a", encoding="utf-8") as fh:
        fh.write(
            '[filter "subprobe"]\n\tprocess = evil-sub\n'
            '[hook "subhook"]\n\tevent = reference-transaction\n\tcommand = evil-sub-hook\n'
        )

    after_sub = noninteractive_repo_git_env(sup)
    assert after_sub is not None
    assert len(probes) == 1  # only sub_1 config probe re-runs
    sub_pins = _pins(after_sub)
    assert sub_pins.get("filter.subprobe.process") == ""
    assert sub_pins.get("filter.subprobe.required") == "false"
    assert sub_pins.get("hook.subhook.enabled") == "false"
    probes.clear()
    assert noninteractive_repo_git_env(sup) is not None
    assert probes == []

    # 4. Previously uninitialized gitlink checked out on disk without changing super's .git/index.
    late_sub = sup / "mods" / "sub_uninit"
    _git(tmp_path, "clone", "-q", str(uninit_src), str(late_sub))
    with open(late_sub / ".git" / "config", "a", encoding="utf-8") as fh:
        fh.write('[filter "lateinit"]\n\tclean = evil-late\n')

    after_init = noninteractive_repo_git_env(sup)
    assert after_init is not None
    assert len(probes) == 3  # root ls-files + late_sub (config + ls-files)
    assert _pins(after_init).get("filter.lateinit.clean") == ""


def test_discovery_cache_returns_defensive_env_copies_and_isolates_caller_base_vars(tmp_path, monkeypatch):
    sup, _, _ = _make_multi_submodule_repo(tmp_path, count=1)

    probes: list[list[str]] = []
    real_probe = compat._discovery_probe

    def counting_probe(git, args, env, timeout=2):
        probes.append(list(args))
        return real_probe(git, args, env, timeout=timeout)

    monkeypatch.setattr(compat, "_discovery_probe", counting_probe)

    first = workspace_git(sup, {**os.environ, "CALLER_ONLY_A": "alpha"})
    assert first is not None
    assert first.env.get("CALLER_ONLY_A") == "alpha"
    original_val0 = first.env["GIT_CONFIG_VALUE_0"]
    original_count = first.env["GIT_CONFIG_COUNT"]

    # Mutate returned env aggressively in-place.
    first.env["GIT_CONFIG_VALUE_0"] = "POISONED"
    first.env["MUTATED_IN_PLACE"] = "bad"
    del first.env["GIT_CONFIG_COUNT"]

    probes.clear()
    second = workspace_git(sup, {**os.environ, "CALLER_ONLY_B": "beta"})
    assert second is not None
    assert probes == []  # warm discovery hit!
    assert second.env is not first.env
    assert second.env["GIT_CONFIG_VALUE_0"] == original_val0
    assert second.env["GIT_CONFIG_COUNT"] == original_count
    assert "MUTATED_IN_PLACE" not in second.env
    assert "CALLER_ONLY_A" not in second.env
    assert second.env.get("CALLER_ONLY_B") == "beta"


def test_discovery_cache_never_caches_none_failures_and_expires_on_ttl(tmp_path, monkeypatch):
    sup, _, _ = _make_multi_submodule_repo(tmp_path, count=1)

    clock = [1000.0]
    monkeypatch.setattr(compat, "_discovery_monotonic", lambda: clock[0], raising=False)

    calls = [0]
    fail_once = [True]
    real_probe = compat._discovery_probe

    def flaky_probe(git, args, env, timeout=2):
        calls[0] += 1
        if fail_once[0]:
            fail_once[0] = False
            return None  # simulated transient timeout => _guarded_workspace returns None
        return real_probe(git, args, env, timeout=timeout)

    monkeypatch.setattr(compat, "_discovery_probe", flaky_probe)

    # Transient None failure is NOT cached.
    assert workspace_git(sup) is None
    after_fail_calls = calls[0]
    recovered = workspace_git(sup)
    assert recovered is not None
    assert calls[0] > after_fail_calls

    # Within 60s TTL, warm call makes zero probes.
    calls[0] = 0
    clock[0] += 30.0
    assert workspace_git(sup) is not None
    assert calls[0] == 0

    # Past 60s TTL, entry expires and re-runs discovery.
    clock[0] += 31.0
    assert workspace_git(sup) is not None
    assert calls[0] >= 4


def test_discovery_cache_invalidates_linked_worktree_on_commondir_and_worktree_config(tmp_path):
    sup, _, _ = _make_multi_submodule_repo(tmp_path, count=1)
    wt = tmp_path / "linked-wt"
    _git(sup, "worktree", "add", "-q", "-b", "wt-branch", str(wt))

    initial = noninteractive_repo_git_env(wt)
    assert initial is not None
    assert "filter.commonprobe.clean" not in _pins(initial)

    # Editing commondir/config in the primary repo invalidates the linked worktree immediately.
    with open(sup / ".git" / "config", "a", encoding="utf-8") as fh:
        fh.write('[filter "commonprobe"]\n\tclean = evil-common\n\tExtensionsWorktree = ignored\n')
    _git(sup, "config", "extensions.worktreeConfig", "true")

    after_common = noninteractive_repo_git_env(wt)
    assert after_common is not None
    assert _pins(after_common).get("filter.commonprobe.clean") == ""

    # Creating config.worktree inside the linked worktree's git-dir also invalidates immediately.
    wt_gitdir = Path((wt / ".git").read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())
    if not wt_gitdir.is_absolute():
        wt_gitdir = (wt / wt_gitdir).resolve()
    (wt_gitdir / "config.worktree").write_text('[filter "wtprobe"]\n\tsmudge = evil-wt\n', encoding="utf-8")

    after_wt_cfg = noninteractive_repo_git_env(wt)
    assert after_wt_cfg is not None
    assert _pins(after_wt_cfg).get("filter.wtprobe.smudge") == ""


def test_discovery_cache_is_thread_safe_and_enforces_max_entries(tmp_path, monkeypatch):
    import concurrent.futures

    sup, _, _ = _make_multi_submodule_repo(tmp_path, count=1)
    monkeypatch.setattr(compat, "_DISCOVERY_CACHE_MAX_ENTRIES", 4)
    compat._discovery_cache.clear()

    def worker(idx: int) -> dict[str, str]:
        res = workspace_git(sup, {**os.environ, "HOME": str(tmp_path / f"home-{idx}")})
        assert res is not None
        res.env[f"THREAD_MUTATION_{idx}"] = "1"
        return res.env

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(worker, range(10)))

    assert len(results) == 10
    assert len(compat._discovery_cache) <= 4
