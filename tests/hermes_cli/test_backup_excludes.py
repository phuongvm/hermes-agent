"""Regression tests for fleet backup exclusion hardening and --exclude-attachments CLI."""

from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

from tests.hermes_cli.test_backup import _make_hermes_tree


def test_excludes_watchdog_caches_bin_state_db_bak_and_bak_t_patterns() -> None:
    from hermes_cli.backup import _should_exclude

    for excluded in (
        "watchdog_packager_cache/pkg-wheel.whl",
        "profiles/coder/watchdog_packager_cache/index.json",
        "watchdog_control_gate_venvs/gate-py312/pyvenv.cfg",
        "profiles/coder/watchdog_control_gate_venvs/env/lib/site.py",
        "bin/rg.exe",
        "profiles/coder/bin/helper",
        "state.db.bak",
        "state.db.bak_20261022_172946",
        "state.db.bak_cleanup_1792655713",
        "profiles/coder/state.db.bak_20261022_172946",
        "state.db.bak-t_1729460000",
        "profiles/lambert/state.db.bak-t_20261101",
        "memory_store.db.bak-t_1729460000",
    ):
        assert _should_exclude(Path(excluded)), f"expected excluded: {excluded}"

    for kept in (
        "state.db",
        "profiles/coder/state.db",
        "config.yaml.bak",
        "skills/my-skill/notes.bak",
        "memories/important.bak",
    ):
        assert not _should_exclude(Path(kept)), f"expected kept: {kept}"


def test_exclude_attachments_flag_controls_root_and_profile_attachments_only() -> None:
    from hermes_cli.backup import _should_exclude

    assert not _should_exclude(Path("attachments/disclosure-npc-intake/mia_blend.zip"))
    assert not _should_exclude(Path("profiles/coder/attachments/donor.zip"))
    assert not _should_exclude(Path("skills/my-skill/attachments/sample.txt"))

    assert _should_exclude(
        Path("attachments/disclosure-npc-intake/mia_blend.zip"),
        exclude_attachments=True,
    )
    assert _should_exclude(
        Path("profiles/coder/attachments/donor.zip"),
        exclude_attachments=True,
    )
    assert not _should_exclude(
        Path("skills/my-skill/attachments/sample.txt"),
        exclude_attachments=True,
    )


def test_backup_parser_and_create_backup_wire_exclude_attachments_and_bloat_exclusions(
    tmp_path: Path, monkeypatch
) -> None:
    from hermes_cli.backup import create_backup
    from hermes_cli.main import cmd_backup
    from hermes_cli.subcommands.backup import build_backup_parser

    parser = argparse.ArgumentParser()
    build_backup_parser(parser.add_subparsers(dest="command"), cmd_backup=cmd_backup)
    assert parser.parse_args(["backup"]).exclude_attachments is False
    assert parser.parse_args(["backup", "--exclude-attachments"]).exclude_attachments is True

    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    _make_hermes_tree(hermes_home)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    bloat_files = (
        "watchdog_packager_cache/wheel.whl",
        "watchdog_control_gate_venvs/v1/lib/x.py",
        "bin/tool.exe",
        "profiles/coder/bin/shim",
        "state.db.bak_20261022_172946",
        "state.db.bak_cleanup_1792655713",
        "profiles/coder/state.db.bak-t_1729460000",
        "memory_store.db.bak-t_1729460000",
    )
    for rel in bloat_files:
        p = hermes_home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"bloat")

    for rel in (
        "config.yaml.bak",
        "attachments/donor/mia_blend.zip",
        "profiles/coder/attachments/eva.zip",
        "skills/my-skill/attachments/keep.txt",
    ):
        p = hermes_home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("payload\n")

    default_zip = tmp_path / "default-backup.zip"
    assert create_backup(output=str(default_zip), keep=0) is True
    with zipfile.ZipFile(default_zip) as zf:
        default_names = {n.replace("\\", "/") for n in zf.namelist()}
    for rel in bloat_files:
        assert rel not in default_names, rel
    assert "config.yaml.bak" in default_names
    assert "attachments/donor/mia_blend.zip" in default_names
    assert "profiles/coder/attachments/eva.zip" in default_names
    assert "skills/my-skill/attachments/keep.txt" in default_names

    opt_out_zip = tmp_path / "no-attachments.zip"
    parsed = parser.parse_args(["backup", "-o", str(opt_out_zip), "-k", "0", "--exclude-attachments"])
    parsed.func(parsed)
    with zipfile.ZipFile(opt_out_zip) as zf:
        slim_names = {n.replace("\\", "/") for n in zf.namelist()}
    for rel in bloat_files:
        assert rel not in slim_names, rel
    assert "attachments/donor/mia_blend.zip" not in slim_names
    assert "profiles/coder/attachments/eva.zip" not in slim_names
    assert "config.yaml.bak" in slim_names
    assert "skills/my-skill/attachments/keep.txt" in slim_names
