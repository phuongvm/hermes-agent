"""Task 2.1 — Selective auto_host plugin isolation & CI-2 readiness partition audit gate."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI

WORKTREES_ROOT = Path("O:/workspaces/.worktrees")
REAL_WORKTREE_PLUGIN_DIRS: dict[str, Path] = {
    "openspec": WORKTREES_ROOT / "wt-sluggishness-openspec",
    "radar": WORKTREES_ROOT / "wt-sluggishness-workspaces" / "ai_agents" / "hermes-agent" / "plugins" / "radar",
    "redline": WORKTREES_ROOT / "wt-sluggishness-redline",
    "crew": WORKTREES_ROOT / "wt-sluggishness-crew",
}

HOST_READY_PLUGINS = ("openspec", "radar", "redline", "advanced-delegation", "crew")
IN_PROCESS_ONLY_PLUGINS = ("camofox", "deskrpg")


def _build_synthetic_plugin_catalog(root: Path) -> dict[str, Path]:
    """Create faithful synthetic trees matching the 7 agent4070 plugin isolation signatures."""
    dirs: dict[str, Path] = {}

    for name in HOST_READY_PLUGINS:
        pdir = root / name
        (pdir / "dashboard").mkdir(parents=True)
        (pdir / "plugin.yaml").write_text(f"name: {name}\nversion: '1.0.0'\n", encoding="utf-8")
        (pdir / "__init__.py").write_text(
            "def register(ctx):\n"
            "    ctx.register_hook('post_tool_call', lambda **kw: None)\n",
            encoding="utf-8",
        )
        (pdir / "dashboard" / "manifest.json").write_text(
            f'{{"name": "{name}", "api": "plugin_api.py"}}\n',
            encoding="utf-8",
        )
        (pdir / "dashboard" / "plugin_api.py").write_text(
            "from fastapi import APIRouter\n"
            "router = APIRouter()\n"
            "@router.get('/ping')\n"
            "def ping():\n"
            f"    return {{'plugin': '{name}', 'mode': 'in_process_imported'}}\n",
            encoding="utf-8",
        )
        dirs[name] = pdir

    # camofox uses ctx.register_browser_page_backend() in <plugin_root>/__init__.py
    camofox = root / "camofox"
    (camofox / "dashboard").mkdir(parents=True)
    (camofox / "plugin.yaml").write_text("name: camofox\nversion: '1.0.0'\n", encoding="utf-8")
    (camofox / "__init__.py").write_text(
        "def register(ctx):\n"
        "    ctx.register_browser_page_backend('camofox', lambda *a, **k: None)\n",
        encoding="utf-8",
    )
    (camofox / "dashboard" / "manifest.json").write_text(
        '{"name": "camofox", "api": "plugin_api.py"}\n',
        encoding="utf-8",
    )
    (camofox / "dashboard" / "plugin_api.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/ping')\n"
        "def ping():\n"
        "    return {'plugin': 'camofox', 'in_process': True}\n",
        encoding="utf-8",
    )
    dirs["camofox"] = camofox

    # deskrpg uses ctx.register_platform_handler() in <plugin_root>/deskrpg_plugin/__init__.py
    deskrpg = root / "deskrpg"
    (deskrpg / "deskrpg_plugin").mkdir(parents=True)
    (deskrpg / "dashboard").mkdir(parents=True)
    (deskrpg / "plugin.yaml").write_text("name: deskrpg\nversion: '1.0.0'\n", encoding="utf-8")
    (deskrpg / "__init__.py").write_text(
        "from .deskrpg_plugin import setup\n"
        "def register(ctx):\n"
        "    setup(ctx)\n",
        encoding="utf-8",
    )
    (deskrpg / "deskrpg_plugin" / "__init__.py").write_text(
        "def setup(ctx):\n"
        "    ctx.register_platform_handler('telegram', lambda app: None)\n",
        encoding="utf-8",
    )
    (deskrpg / "dashboard" / "manifest.json").write_text(
        '{"name": "deskrpg", "api": "plugin_api.py"}\n',
        encoding="utf-8",
    )
    (deskrpg / "dashboard" / "plugin_api.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/ping')\n"
        "def ping():\n"
        "    return {'plugin': 'deskrpg', 'in_process': True}\n",
        encoding="utf-8",
    )
    dirs["deskrpg"] = deskrpg

    return dirs


def test_ci2_auto_host_partition_on_synthetic_and_live_agent4070_plugins(tmp_path, caplog):
    """CI-2: openspec, radar, redline, advanced-delegation, crew -> host; camofox, deskrpg -> in_process."""
    from hermes_cli.plugin_isolation import (
        ISOLATION_AUTO_HOST,
        ISOLATION_HOST,
        ISOLATION_IN_PROCESS,
        isolation_mode,
        resolve_plugin_isolation,
    )
    from hermes_cli.plugin_isolation_audit import audit_plugin_dir

    cfg = {"plugins": {"isolation": "auto_host"}}
    assert ISOLATION_AUTO_HOST == "auto_host"
    assert isolation_mode(cfg) == ISOLATION_AUTO_HOST

    plugin_dirs = _build_synthetic_plugin_catalog(tmp_path / "plugins")

    for name in HOST_READY_PLUGINS:
        report = audit_plugin_dir(plugin_dirs[name])
        assert report.host_ready is True, f"{name} expected host_ready=True, got {report}"
        mode, reason = resolve_plugin_isolation(
            name, source="user", plugin_dir=plugin_dirs[name], config=cfg
        )
        assert mode == ISOLATION_HOST, f"{name} expected ISOLATION_HOST, got {mode} ({reason})"

    for name in IN_PROCESS_ONLY_PLUGINS:
        report = audit_plugin_dir(plugin_dirs[name])
        assert report.host_ready is False, f"{name} expected host_ready=False, got {report}"
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="hermes_cli.plugins"):
            mode, reason = resolve_plugin_isolation(
                name, source="user", plugin_dir=plugin_dirs[name], config=cfg
            )
        assert mode == ISOLATION_IN_PROCESS, (
            f"{name} expected ISOLATION_IN_PROCESS, got {mode} ({reason})"
        )
        assert "host_ready=False" in reason or "in-process" in reason.lower()
        assert any(name in rec.getMessage() for rec in caplog.records), (
            f"expected structured fallback log for {name}"
        )

    # Also audit real sibling worktree checkouts outside HERMES_HOME when present on disk.
    for name, real_dir in REAL_WORKTREE_PLUGIN_DIRS.items():
        if (real_dir / "plugin.yaml").is_file() or (real_dir / "__init__.py").is_file():
            real_report = audit_plugin_dir(real_dir)
            assert real_report.host_ready is True, f"[worktree] {name} expected host_ready=True, got {real_report}"
            real_mode, _ = resolve_plugin_isolation(
                name, source="user", plugin_dir=real_dir, config=cfg
            )
            assert real_mode == ISOLATION_HOST


def test_strict_host_mode_remains_fail_closed_without_in_process_fallback(tmp_path):
    """Strict plugins.isolation: host MUST NOT fall back to in_process even when host_ready=False."""
    from hermes_cli.plugin_isolation import ISOLATION_HOST, resolve_plugin_isolation

    dirs = _build_synthetic_plugin_catalog(tmp_path / "plugins")
    strict_cfg = {"plugins": {"isolation": "host"}}

    for name in (*HOST_READY_PLUGINS, *IN_PROCESS_ONLY_PLUGINS):
        mode, _reason = resolve_plugin_isolation(
            name, source="user", plugin_dir=dirs[name], config=strict_cfg
        )
        assert mode == ISOLATION_HOST


def test_auto_host_per_plugin_overrides_and_trust_boundaries(tmp_path):
    """plugins.isolation_overrides.<name> governs auto_host while bundled/project remain in-process."""
    from hermes_cli.plugin_isolation import (
        ISOLATION_HOST,
        ISOLATION_IN_PROCESS,
        resolve_plugin_isolation,
    )

    dirs = _build_synthetic_plugin_catalog(tmp_path / "plugins")
    cfg = {
        "plugins": {
            "isolation": "auto_host",
            "isolation_overrides": {
                "openspec": "in_process",
                "camofox": "host",
            },
        }
    }

    mode_os, reason_os = resolve_plugin_isolation(
        "openspec", source="user", plugin_dir=dirs["openspec"], config=cfg
    )
    assert mode_os == ISOLATION_IN_PROCESS
    assert "isolation_overrides" in reason_os

    mode_cf, reason_cf = resolve_plugin_isolation(
        "camofox", source="user", plugin_dir=dirs["camofox"], config=cfg
    )
    assert mode_cf == ISOLATION_HOST
    assert "isolation_overrides" in reason_cf

    # Bundled and project trust boundaries always stay ISOLATION_IN_PROCESS ahead of auto_host/overrides.
    for protected_source in ("bundled", "project"):
        mode_prot, _ = resolve_plugin_isolation(
            "camofox", source=protected_source, plugin_dir=dirs["camofox"], config=cfg
        )
        assert mode_prot == ISOLATION_IN_PROCESS


def test_resolve_plugin_isolation_memoizes_audit_until_source_changes(tmp_path, monkeypatch):
    """audit_plugin_dir() is memoized by directory signature and re-runs only when files change."""
    from hermes_cli import plugin_isolation, plugin_isolation_audit

    dirs = _build_synthetic_plugin_catalog(tmp_path / "plugins")
    target = dirs["radar"]
    calls: list[Path] = []
    real_audit = plugin_isolation_audit.audit_plugin_dir

    def spy_audit(pdir: Path, manifest=None):
        calls.append(Path(pdir))
        return real_audit(pdir, manifest)

    monkeypatch.setattr(plugin_isolation_audit, "audit_plugin_dir", spy_audit)
    if hasattr(plugin_isolation, "_clear_audit_cache"):
        plugin_isolation._clear_audit_cache()

    cfg = {"plugins": {"isolation": "auto_host"}}
    assert plugin_isolation.resolve_plugin_isolation("radar", source="user", plugin_dir=target, config=cfg)[0] == "host"
    assert plugin_isolation.resolve_plugin_isolation("radar", source="user", plugin_dir=target, config=cfg)[0] == "host"
    assert len(calls) == 1

    # Mutating __init__.py invalidates the signature and re-audits -> now in_process!
    init_py = target / "__init__.py"
    init_py.write_text(
        "def register(ctx):\n    ctx.register_platform('x', 'X', adapter_factory=None, check_fn=None)\n",
        encoding="utf-8",
    )
    st = init_py.stat()
    os.utime(init_py, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert plugin_isolation.resolve_plugin_isolation("radar", source="user", plugin_dir=target, config=cfg)[0] == "in_process"
    assert len(calls) == 2


def test_plugins_loader_and_web_server_dashboard_share_auto_host_seam_with_parent_dir(
    tmp_path, monkeypatch
):
    """Hardening Note #1: _mount_one_plugin_api passes Path(plugin['_dir']).parent so camofox/deskrpg stay in-process."""
    from fastapi.testclient import TestClient
    from hermes_cli import plugin_isolation, web_server_dashboard
    from hermes_cli.plugins import PluginManager

    dirs = _build_synthetic_plugin_catalog(tmp_path / "plugins")
    cfg = {"plugins": {"isolation": "auto_host"}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)

    # 1. Verify PluginManager._runs_in_plugin_host()
    mgr = PluginManager()
    for name in HOST_READY_PLUGINS:
        manifest = SimpleNamespace(name=name, source="user", path=dirs[name])
        assert mgr._runs_in_plugin_host(manifest) is True, f"{name} should run in plugin host"
    for name in IN_PROCESS_ONLY_PLUGINS:
        manifest = SimpleNamespace(name=name, source="user", path=dirs[name])
        assert mgr._runs_in_plugin_host(manifest) is False, f"{name} must stay in-process"
    bundled_manifest = SimpleNamespace(name="hermes-achievements", source="bundled", path=dirs["openspec"])
    assert mgr._runs_in_plugin_host(bundled_manifest) is False

    # 2. Verify web_server_dashboard._mount_one_plugin_api() with plugin["_dir"] == <plugin_root>/dashboard
    hosted_mounted: list[str] = []

    def fake_mount_hosted(app, plugin: dict[str, Any], api_file_name: str) -> None:
        hosted_mounted.append(plugin["name"])

    monkeypatch.setattr(web_server_dashboard, "_mount_hosted_plugin_api", fake_mount_hosted)

    app = FastAPI()
    enabled_set = set(HOST_READY_PLUGINS) | set(IN_PROCESS_ONLY_PLUGINS) | {"evil-proj"}
    disabled_set: set[str] = set()

    for name in (*HOST_READY_PLUGINS, *IN_PROCESS_ONLY_PLUGINS):
        plugin_entry = {
            "name": name,
            "source": "user",
            "_dir": str(dirs[name] / "dashboard"),  # <plugin_root>/dashboard!
            "_api_file": "plugin_api.py",
        }
        assert web_server_dashboard._mount_one_plugin_api(app, plugin_entry, enabled_set, disabled_set) is True

    # Project plugin must STILL be rejected (GHSA-5qr3-c538-wm9j).
    proj_entry = {
        "name": "evil-proj",
        "source": "project",
        "_dir": str(dirs["openspec"] / "dashboard"),
        "_api_file": "plugin_api.py",
    }
    assert web_server_dashboard._mount_one_plugin_api(app, proj_entry, enabled_set, disabled_set) is False

    assert hosted_mounted == list(HOST_READY_PLUGINS)

    # camofox and deskrpg mounted their real routers in-process and serve HTTP 200 cleanly.
    client = TestClient(app)
    for name in IN_PROCESS_ONLY_PLUGINS:
        resp = client.get(f"/api/plugins/{name}/ping")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"plugin": name, "in_process": True}


def test_channel_buffers_raw_pipe_reader_without_one_byte_read_storm():
    """Channel wrapping an unbuffered RawIOBase (Popen bufsize=0) must read in chunks, not 1 byte/syscall."""
    import io
    import json
    from hermes_cli.plugin_host_wire import Channel

    payload = (
        json.dumps({"id": 1, "result": {"blob": "x" * 100_000}}) + "\n"
    ).encode("utf-8")

    class CountingRawPipe(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            self._buf = memoryview(data)
            self._pos = 0
            self.read_calls = 0

        def readable(self) -> bool:
            return True

        def readinto(self, b) -> int:
            self.read_calls += 1
            if self._pos >= len(self._buf):
                return 0
            # Simulate OS anonymous pipe chunking (up to 16 KiB per ReadFile).
            n = min(len(b), len(self._buf) - self._pos, 16384)
            b[:n] = self._buf[self._pos : self._pos + n]
            self._pos += n
            return n

    raw_in = CountingRawPipe(payload)
    raw_out = io.BytesIO()
    ch = Channel(raw_in, raw_out, lambda m, p, o: None, name="test-raw-pipe")
    ch._read_loop()
    assert raw_in.read_calls <= 12, (
        f"Expected chunked buffered reads (<=12 syscalls for 100 KB), got {raw_in.read_calls} syscalls"
    )


def test_plugin_host_asgi_request_revalidates_etag_and_preserves_caller_304(tmp_path, monkeypatch):
    """PluginHost.asgi_request sends conditional If-None-Match across IPC for ETag-bearing GETs."""
    from hermes_cli.plugin_host import PluginHost

    fake_mgr = SimpleNamespace(owner_home=str(tmp_path))
    host = PluginHost(fake_mgr)
    monkeypatch.setattr(host, "ensure_started", lambda: None)
    monkeypatch.setattr("hermes_cli.plugin_isolation.refuse_moved_plugin_dir", lambda _d: None)

    rpc_calls: list[dict[str, Any]] = []
    current_etag = '"etag-v1"'
    current_body = b'{"sources": [' + (b"1," * 50_000) + b"1]}"

    def fake_call(method: str, params: dict[str, Any], **kwargs) -> dict[str, Any]:
        assert method == "asgi"
        rpc_calls.append(params)
        hdr_map = {str(k).lower(): str(v) for k, v in (params.get("headers") or [])}
        if params["method"] == "GET" and hdr_map.get("if-none-match") == current_etag:
            return {
                "status": 304,
                "headers": [["etag", current_etag]],
                "body": b"",
            }
        if params["method"] == "POST":
            return {"status": 200, "headers": [], "body": b'{"ok":true}'}
        return {
            "status": 200,
            "headers": [["content-type", "application/json"], ["etag", current_etag]],
            "body": current_body,
        }

    monkeypatch.setattr(host, "_call", fake_call)

    # 1. Cold GET without If-None-Match -> fetches 200 + caches ETag/body in parent.
    r1 = host.asgi_request(
        "openspec", str(tmp_path), "plugin_api.py", "GET", "/sources", "cwd=O%3A%5Cworkspaces",
        [["accept", "application/json"]], b"", authenticated=True, revision="rev1",
    )
    assert r1["status"] == 200
    assert r1["body"] == current_body

    # 2. Second GET without If-None-Match -> parent injects If-None-Match over IPC, receives 0-byte 304,
    #    and reconstructs full 200 response for the caller without transferring 100 KB over the pipe!
    r2 = host.asgi_request(
        "openspec", str(tmp_path), "plugin_api.py", "GET", "/sources", "cwd=O%3A%5Cworkspaces",
        [["accept", "application/json"]], b"", authenticated=True, revision="rev1",
    )
    assert any(str(k).lower() == "if-none-match" for k, _ in rpc_calls[-1]["headers"]), (
        "Expected PluginHost.asgi_request to inject If-None-Match on warm ETag revalidation"
    )
    assert r2["status"] == 200
    assert r2["body"] == current_body

    # 3. Caller explicitly supplying matching If-None-Match still receives true 304 empty body.
    r304 = host.asgi_request(
        "openspec", str(tmp_path), "plugin_api.py", "GET", "/sources", "cwd=O%3A%5Cworkspaces",
        [["if-none-match", current_etag]], b"", authenticated=True, revision="rev1",
    )
    assert r304["status"] == 304
    assert r304["body"] == b""

    # 4. Child ETag rotation immediately returns fresh 200 payload (zero stale window).
    current_etag = '"etag-v2"'
    current_body = b'{"sources": ["updated"]}'
    r3 = host.asgi_request(
        "openspec", str(tmp_path), "plugin_api.py", "GET", "/sources", "cwd=O%3A%5Cworkspaces",
        [["accept", "application/json"]], b"", authenticated=True, revision="rev1",
    )
    assert r3["status"] == 200
    assert r3["body"] == b'{"sources": ["updated"]}'

    # 5. Non-GET mutation invalidates cached ETag for that plugin.
    host.asgi_request(
        "openspec", str(tmp_path), "plugin_api.py", "POST", "/sources", "",
        [], b"{}", authenticated=True, revision="rev1",
    )
    host.asgi_request(
        "openspec", str(tmp_path), "plugin_api.py", "GET", "/sources", "cwd=O%3A%5Cworkspaces",
        [["accept", "application/json"]], b"", authenticated=True, revision="rev1",
    )
    assert not any(str(k).lower() == "if-none-match" for k, _ in rpc_calls[-1]["headers"])
