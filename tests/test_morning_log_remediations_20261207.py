from __future__ import annotations

import logging
import os
from pathlib import Path

import httpx
import pytest


def test_dir_listing_items_skips_windows_nul_device_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows literal 'NUL' entry resolves to \\\\.\\NUL in ntpath.relpath and must not crash complete.path."""
    import contextlib
    from tui_gateway import methods_complete, methods_complete_helpers

    (tmp_path / "alpha.md").write_text("a", encoding="utf-8")
    (tmp_path / "zeta.py").write_text("z", encoding="utf-8")

    # Bind required globals onto methods_complete just as tui_gateway/server.py does
    ns = dict(methods_complete.__dict__)
    ns.update(
        {
            "os": os,
            "contextlib": contextlib,
            "_FUZZY_FALLBACK_EXCLUDES": methods_complete_helpers._FUZZY_FALLBACK_EXCLUDES,
            "_effective_terminal_backend": lambda: "local",
            "_normalize_completion_path": lambda p: os.path.expanduser(p),
        }
    )
    fn = type(methods_complete._dir_listing_items)(
        methods_complete._dir_listing_items.__code__,
        ns,
    )

    monkeypatch.setattr(os, "listdir", lambda _p: ["alpha.md", "NUL", "zeta.py"])
    items = fn(str(tmp_path), "@file:", "", "file", True, None, True)
    texts = [it["text"] for it in items]
    assert "@file:alpha.md" in texts
    assert "@file:zeta.py" in texts
    assert not any("NUL" in t for t in texts)

    monkeypatch.setattr(os, "walk", lambda _r, followlinks=False: [(str(tmp_path), [], ["alpha.md", "NUL", "CON.txt"])])
    walked = list(methods_complete_helpers._walk_repo_files(str(tmp_path)))
    assert walked == ["alpha.md"] or (os.name != "nt" and "alpha.md" in walked)


def test_pending_skills_excludes_dot_cursor_metadata_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Dot-prefixed sidecars like .pending_cursor.json must not be counted or listed as pending records."""
    import approval.write_approval as wa

    monkeypatch.setattr(wa, "get_hermes_home", lambda: tmp_path)
    r1 = wa.stage_write("skills", {"action": "patch", "name": "skill-a"}, summary="s1", origin="foreground")
    r2 = wa.stage_write("skills", {"action": "patch", "name": "skill-b"}, summary="s2", origin="foreground")

    cursor_file = tmp_path / "pending" / "skills" / ".pending_cursor.json"
    cursor_file.write_text('{"offset": 10, "updated_at": 12345}', encoding="utf-8")

    assert wa.pending_count("skills") == 2
    listed = wa.list_pending("skills")
    assert [r["id"] for r in listed] == [r1["id"], r2["id"]]


def test_backup_excludes_transient_refresh_lock_but_keeps_token_json(tmp_path: Path) -> None:
    """Transient *.refresh.lock sidecars must be excluded while preserving mcp-tokens/*.json."""
    import hermes_cli.backup as bk

    assert bk._should_exclude(Path("mcp-tokens/cloudflare.json.refresh.lock")) is True
    assert bk._should_exclude(Path("mcp-tokens/cloudflare.json")) is False

    ext_dir = tmp_path / "mcp-tokens"
    ext_dir.mkdir(parents=True)
    tok_json = ext_dir / "cloudflare.json"
    tok_lock = ext_dir / "cloudflare.json.refresh.lock"
    tok_json.write_text("{}", encoding="utf-8")
    tok_lock.write_text("lock", encoding="utf-8")

    collected = [p.name for p in bk._iter_external_files(ext_dir)]
    assert collected == ["cloudflare.json"]


def test_account_usage_401_warning_attributes_slot_and_per_slot_cooldown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """401 usage warnings must identify non-secret identity_id & read_only mode without cross-slot suppression."""
    import agent.account_usage as au

    def fake_ro_fetcher(_base_url, _api_key):
        req = httpx.Request("GET", "https://chatgpt.com/backend-api/wham/usage")
        resp = httpx.Response(401, request=req)
        raise httpx.HTTPStatusError("401 Unauthorized", request=req, response=resp)

    monkeypatch.setitem(au._READ_ONLY_USAGE_FETCHERS, "openai-codex", fake_ro_fetcher)
    with au._auth_failure_warn_lock:
        au._auth_failure_warned.clear()

    null_handler = logging.NullHandler()
    au.logger.addHandler(null_handler)
    try:
        with caplog.at_level(logging.WARNING, logger=au.logger.name):
            res1 = au.fetch_account_usage("openai-codex", read_only=True, identity_id="pool:3a9dcf")
            res2 = au.fetch_account_usage("openai-codex", read_only=True, identity_id="pool:3a9dcf")
            res3 = au.fetch_account_usage("openai-codex", read_only=True, identity_id="singleton:codex-cli")
    finally:
        au.logger.removeHandler(null_handler)

    assert res1 is None and res2 is None and res3 is None
    warns = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warns) == 2
    assert "pool:3a9dcf" in warns[0] and "read_only=True" in warns[0]
    assert "singleton:codex-cli" in warns[1] and "read_only=True" in warns[1]
