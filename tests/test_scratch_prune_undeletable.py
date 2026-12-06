"""An idle scratch entry this user cannot read or delete is reported once and not re-walked hourly."""

import errno
import json
import os
import stat
import time

import pytest

import hermes_constants_scratch as scratch
import hermes_constants_scratch_stuck as stuck


def _posix_non_root(fn):
    fn = pytest.mark.platforms("posix")(fn)
    return pytest.mark.skipif(
        not hasattr(os, "getuid") or os.getuid() == 0,  # windows-footgun: ok — guarded by hasattr
        reason="needs a non-root user: root deletes through a read-only dir",
    )(fn)

OLD = time.time() - 48 * 3600


def _undeletable_entry(root, name="lane"):
    """``<name>/ro/blob`` with ``ro`` mode 0500: rmtree removes everything else and fails
    on ``blob`` with EACCES, the same residue a root-owned container write leaves."""
    entry = root / name
    ro = entry / "ro"
    ro.mkdir(parents=True)
    (entry / "deletable.txt").write_text("x", encoding="utf-8")
    (ro / "blob").write_text("left by a container", encoding="utf-8")
    for p in (ro / "blob", entry / "deletable.txt", ro, entry):
        os.utime(p, (OLD, OLD))
    ro.chmod(stat.S_IRUSR | stat.S_IXUSR)
    return entry, ro


def _walk_spy(monkeypatch, root):
    """Every directory listing under *root* other than root itself (idle scan, size walk, rmtree)."""
    walked = []
    real_scandir = os.scandir

    def scandir(path=".", *a, **k):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path).startswith(str(root) + os.sep):
            walked.append(os.fspath(path))
        return real_scandir(path, *a, **k)

    monkeypatch.setattr(scratch.os, "scandir", scandir)
    monkeypatch.setattr(scratch, "reap_processes_rooted_in", lambda *_a, **_k: 0)
    return walked


def _lines(log_file, entry):
    return [ln for ln in log_file.read_text(encoding="utf-8-sig").splitlines() if repr(str(entry)) in ln]


def _walked(walked, entry):
    return any(p == str(entry) or p.startswith(str(entry) + os.sep) for p in walked)


@_posix_non_root
def test_undeletable_or_unreadable_entry_logged_once_then_skipped_without_walk(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    entry, ro = _undeletable_entry(root)
    # A dir this user may not even list (root-owned 0700): the idle scan itself fails.
    sealed = root / "sealed"
    locked = sealed / "locked"
    locked.mkdir(parents=True)
    (locked / "blob").write_text("unreadable", encoding="utf-8")
    for p in (locked / "blob", locked, sealed):
        os.utime(p, (OLD, OLD))
    locked.chmod(0)
    log_file = tmp_path / "logs" / "scratch-prune.log"
    walked = _walk_spy(monkeypatch, root)
    try:
        assert scratch.prune_idle_entries(root, 24, frozenset(), log_file) == 0
        assert _walked(walked, entry) and _walked(walked, sealed)
        walked.clear()
        # A day later: pass 1's partial delete no longer counts as recent activity, so on
        # main both are walked again (and the sealed one never gets a hint) every hour.
        later = time.time() + 48 * 3600
        monkeypatch.setattr(scratch.time, "time", lambda: later)
        assert scratch.prune_idle_entries(root, 24, frozenset(), log_file) == 0
        for e in (entry, sealed):
            assert not _walked(walked, e), f"a known-stuck entry must not be re-walked every pass: {e}"
            lines = _lines(log_file, e)
            assert len(lines) == 1, lines
            assert f"sudo rm -rf {e}" in lines[0], lines[0]
        assert (ro / "blob").exists()
    finally:
        ro.chmod(0o700)
        locked.chmod(0o700)


@_posix_non_root
def test_fixed_expired_or_other_uid_entry_is_judged_again(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    entry, ro = _undeletable_entry(root)
    other, other_ro = _undeletable_entry(root, "other")
    log_file = tmp_path / "logs" / "scratch-prune.log"
    walked = _walk_spy(monkeypatch, root)
    now = time.time()
    try:
        assert scratch.prune_idle_entries(root, 24, frozenset(), log_file) == 0
        # The user fixes the nested dir only; the top dir's own metadata is not touched.
        top_before = os.lstat(entry)
        ro.chmod(0o700)
        assert os.lstat(entry).st_ctime_ns == top_before.st_ctime_ns
        walked.clear()
        monkeypatch.setattr(scratch.time, "time", lambda: now + 48 * 3600)
        assert scratch.prune_idle_entries(root, 24, frozenset(), log_file) == 1
        assert not entry.exists()
        assert not _walked(walked, other)
        # Still stuck after a week: re-checked once (bounded retry) and reported again.
        monkeypatch.setattr(scratch.time, "time", lambda: now + 9 * 24 * 3600)
        assert scratch.prune_idle_entries(root, 24, frozenset(), log_file) == 0
        assert _walked(walked, other) and len(_lines(log_file, other)) == 2
        # A record made under another uid is not trusted either.
        state_file = root / ".prune_stuck.json"
        state = json.loads(state_file.read_text(encoding="utf-8-sig"))
        state["other"]["uid"] += 1  # a record made by another uid
        state_file.write_text(json.dumps(state), encoding="utf-8")
        walked.clear()
        assert scratch.prune_idle_entries(root, 24, frozenset(), log_file) == 0
        assert _walked(walked, other)
        other_ro.chmod(0o700)
        monkeypatch.setattr(scratch.time, "time", lambda: now + 11 * 24 * 3600)
        assert scratch.prune_idle_entries(root, 24, frozenset(), log_file) == 1
        assert not state_file.exists()
    finally:
        for d in (ro, other_ro):
            if d.exists():
                d.chmod(0o700)


@pytest.mark.platforms("windows")
def test_windows_readonly_file_in_scratch_tree_is_cleared_and_pruned(tmp_path, monkeypatch):
    """ISS-09: git pack/index files under Windows scratch carry FILE_ATTRIBUTE_READONLY; prune
    clears S_IWRITE on EACCES/EPERM and removes the tree cleanly with zero blockers."""
    root = tmp_path / "scratch"
    entry = root / "wt-lane"
    pack_dir = entry / ".git" / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    ro_file = pack_dir / "pack-abc.idx"
    ro_file.write_bytes(b"readonly-pack")
    os.chmod(ro_file, stat.S_IREAD)
    for p in (ro_file, pack_dir, pack_dir.parent, pack_dir.parent.parent, entry):
        os.utime(p, (OLD, OLD))
    log_file = tmp_path / "logs" / "scratch-prune.log"
    monkeypatch.setattr(scratch, "reap_processes_rooted_in", lambda *_a, **_k: 0)
    try:
        assert scratch.prune_idle_entries(root, 24, frozenset(), log_file) == 1
        assert not entry.exists()
        log_text = log_file.read_text(encoding="utf-8-sig")
        assert f"removed {str(entry)!r} (" in log_text
        assert "could not fully remove" not in log_text
    finally:
        if ro_file.exists():
            os.chmod(ro_file, stat.S_IWRITE)


def test_windows_onexc_retries_after_chmod_and_records_blocker_only_if_still_denied(tmp_path, monkeypatch):
    """Portable verification of Windows _onexc: retry succeeds -> no blocker; retry still raises
    PermissionError (e.g. open handle) -> parent dir recorded once in blockers."""
    monkeypatch.setattr(stuck.os, "name", "nt")

    entry_ok = tmp_path / "ok"
    entry_ok.mkdir()
    victim_ok = entry_ok / "readonly.idx"
    victim_ok.write_text("x", encoding="utf-8")

    chmod_calls = []
    real_unlink = os.unlink
    first_attempt = {"failed": False}

    def simulated_nt_unlink(p):
        if os.path.abspath(p) == os.path.abspath(victim_ok) and not first_attempt["failed"]:
            first_attempt["failed"] = True
            raise PermissionError(errno.EACCES, "Access is denied", os.fspath(p))
        return real_unlink(p)

    real_chmod = os.chmod

    def spy_chmod(p, mode, *a, **k):
        chmod_calls.append((os.path.abspath(p), mode))
        return real_chmod(p, mode, *a, **k)

    monkeypatch.setattr(stuck.os, "unlink", simulated_nt_unlink)
    monkeypatch.setattr(stuck.shutil.os, "unlink", simulated_nt_unlink)
    monkeypatch.setattr(stuck.os, "chmod", spy_chmod)

    assert stuck.rmtree_collecting_permission_errors(entry_ok) == []
    assert not entry_ok.exists()
    assert (os.path.abspath(victim_ok), stat.S_IWRITE) in chmod_calls

    entry_locked = tmp_path / "locked"
    (entry_locked / "sub").mkdir(parents=True)
    locked_file = entry_locked / "sub" / "held.db"
    locked_file.write_text("held", encoding="utf-8")

    def always_denied_unlink(p):
        if os.path.abspath(p) == os.path.abspath(locked_file):
            raise PermissionError(errno.EACCES, "Sharing violation", os.fspath(p))
        return real_unlink(p)

    monkeypatch.setattr(stuck.os, "unlink", always_denied_unlink)
    monkeypatch.setattr(stuck.shutil.os, "unlink", always_denied_unlink)

    blockers = stuck.rmtree_collecting_permission_errors(entry_locked)
    assert os.path.abspath(entry_locked / "sub") in {os.path.abspath(b) for b in blockers}
    assert locked_file.exists()
