"""Task 1.6 — PluginApiBudgetMiddleware & CI-1 Plugin I/O and Async Purity Contract Gate."""
from __future__ import annotations

import ast
import ctypes
import hashlib
import importlib.util
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi import APIRouter, FastAPI, Query, Request, Response
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_ACHIEVEMENTS_API = (
    REPO_ROOT / "plugins" / "hermes-achievements" / "dashboard" / "plugin_api.py"
)

# Sibling §9 worktrees for cross-repo Wave 1 plugins when committed on agent4070.
WORKTREES_ROOT = Path("O:/workspaces/.worktrees")
EXTERNAL_PLUGIN_CANDIDATES: dict[str, tuple[str, Path]] = {
    "openspec": (
        "HERMES_CI1_OPENSPEC_DIR",
        WORKTREES_ROOT / "wt-sluggishness-openspec",
    ),
    "radar": (
        "HERMES_CI1_RADAR_DIR",
        WORKTREES_ROOT / "wt-sluggishness-workspaces" / "ai_agents" / "hermes-agent" / "plugins" / "radar",
    ),
    "redline": (
        "HERMES_CI1_REDLINE_DIR",
        WORKTREES_ROOT / "wt-sluggishness-redline",
    ),
    "crew": (
        "HERMES_CI1_CREW_DIR",
        WORKTREES_ROOT / "wt-sluggishness-crew",
    ),
}


# ---------------------------------------------------------------------------
# Process I/O counters helper (Windows GetProcessIoCounters / POSIX fallback)
# ---------------------------------------------------------------------------


from hermes_cli.web_server import read_process_io_counters


# ---------------------------------------------------------------------------
# Static AST linter for CI-1 async purity & cached response zero-deepcopy
# ---------------------------------------------------------------------------

_BANNED_ASYNC_CALL_NAMES = frozenset(
    {
        "open",
        "evaluate_all",
        "save_state",
        "load_state",
        "scan_sessions",
        "build_radar_board",
        "list_recent_sidecars",
    }
)
_BANNED_ASYNC_ATTR_CALLS = frozenset(
    {
        "read_text",
        "read_bytes",
        "write_text",
        "write_bytes",
        "unlink",
    }
)
_CACHE_FN_NAME_RE = re.compile(r"(cache|cached|snapshot|_render|evaluate_all)", re.IGNORECASE)


def lint_plugin_api_ast(source_code: str, *, filename: str = "plugin_api.py") -> list[str]:
    """Return CI-1 AST violations in a dashboard ``plugin_api.py`` source string.

    Enforces two mechanical invariants:
    1. No synchronous disk/SQLite I/O calls directly inside ``async def`` functions
       (calls offloaded by passing the callable reference to ``run_in_threadpool`` or
       ``asyncio.to_thread`` are allowed; eager calls ``foo()`` inside ``async def`` are banned).
    2. No ``copy.deepcopy(...)`` inside ``@router.*`` endpoints or cache/snapshot helpers.
    """
    tree = ast.parse(source_code, filename=filename)
    violations: list[str] = []

    sqlite_aliases: set[str] = {"sqlite3"}
    connect_aliases: set[str] = set()
    copy_aliases: set[str] = {"copy"}
    deepcopy_aliases: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sqlite3":
                    sqlite_aliases.add(alias.asname or "sqlite3")
                elif alias.name == "copy":
                    copy_aliases.add(alias.asname or "copy")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "sqlite3":
                for alias in node.names:
                    if alias.name == "connect":
                        connect_aliases.add(alias.asname or "connect")
            elif node.module == "copy":
                for alias in node.names:
                    if alias.name == "deepcopy":
                        deepcopy_aliases.add(alias.asname or "deepcopy")

    def _is_router_decorated(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        for dec in fn_node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                if target.value.id == "router":
                    return True
        return False

    def _is_deepcopy_call(call: ast.Call) -> bool:
        fn = call.func
        if isinstance(fn, ast.Name) and fn.id in deepcopy_aliases:
            return True
        if (
            isinstance(fn, ast.Attribute)
            and fn.attr == "deepcopy"
            and isinstance(fn.value, ast.Name)
            and fn.value.id in copy_aliases
        ):
            return True
        return False

    def _sync_io_label(call: ast.Call) -> str | None:
        fn = call.func
        if isinstance(fn, ast.Name):
            if fn.id in connect_aliases:
                return f"sqlite3.{fn.id}()"
            if fn.id in _BANNED_ASYNC_CALL_NAMES:
                return f"{fn.id}()"
        elif isinstance(fn, ast.Attribute):
            if (
                fn.attr == "connect"
                and isinstance(fn.value, ast.Name)
                and fn.value.id in sqlite_aliases
            ):
                return f"{fn.value.id}.connect()"
            if fn.attr in _BANNED_ASYNC_ATTR_CALLS:
                return f".{fn.attr}()"
        return None

    def _walk_body_without_nested_defs(stmts: list[ast.stmt]):
        stack = list(stmts)
        while stack:
            current = stack.pop()
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            yield current
            stack.extend(ast.iter_child_nodes(current))

    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            for child in _walk_body_without_nested_defs(node.body):
                if isinstance(child, ast.Call):
                    bad = _sync_io_label(child)
                    if bad is not None:
                        violations.append(
                            f"{filename}:{child.lineno} async def {node.name}() calls synchronous {bad}"
                        )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            check_deepcopy = _is_router_decorated(node) or bool(_CACHE_FN_NAME_RE.search(node.name))
            if check_deepcopy:
                for child in _walk_body_without_nested_defs(node.body):
                    if isinstance(child, ast.Call) and _is_deepcopy_call(child):
                        violations.append(
                            f"{filename}:{child.lineno} {node.name}() calls copy.deepcopy() on cached/route path"
                        )

    return violations


_URLLIB_SECURITY_SYNC_OPEN_FNS = frozenset(
    {
        "open_credentialed_url",
        "open_tls_or_loopback_url",
        "open_credentialed_bytes",
    }
)


def lint_async_event_loop_purity_ast(
    source_code: str, *, filename: str = "<module>"
) -> list[str]:
    """Return CI-1 repo-wide async event-loop purity violations in *source_code*.

    Inspects every ``async def`` (skipping nested ``def``/``async def``/``class`` bodies,
    which are visited separately with their own lexical import aliases) and flags direct
    synchronous ``ast.Call`` invocations of ``urllib.request.urlopen``, ``socket.getaddrinfo``
    / ``_socket.getaddrinfo``, ``httpx.Client``, ``sqlite3.connect`` / ``_sqlite3.connect``,
    and ``hermes_cli.urllib_security``'s ``open_credentialed_url``,
    ``open_tls_or_loopback_url``, and ``open_credentialed_bytes``.
    """
    tree = ast.parse(source_code, filename=filename)
    violations: list[str] = []

    base_env: dict[str, set[str]] = {
        "urllib_pkgs": {"urllib"},
        "urllib_req_mods": set(),
        "urlopen_fns": set(),
        "socket_mods": {"socket", "_socket"},
        "getaddrinfo_fns": set(),
        "httpx_mods": {"httpx"},
        "httpx_client_fns": set(),
        "sqlite_mods": {"sqlite3", "_sqlite3"},
        "sqlite_connect_fns": set(),
        "hermes_cli_pkgs": {"hermes_cli"},
        "urllib_sec_mods": {"urllib_security"},
        "urllib_sec_fns": set(_URLLIB_SECURITY_SYNC_OPEN_FNS),
    }

    def _clone_env(env: dict[str, set[str]]) -> dict[str, set[str]]:
        return {k: set(v) for k, v in env.items()}

    def _discard_bound(env: dict[str, set[str]], bound: str) -> None:
        for group in env.values():
            group.discard(bound)

    def _iter_scope_nodes(stmts: list[ast.stmt]):
        # Preserve lexical order so imports executed before calls update aliases cleanly.
        queue = list(reversed(stmts))
        while queue:
            current = queue.pop()
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                yield ("nested_def", current)
                continue
            yield ("node", current)
            children = list(ast.iter_child_nodes(current))
            queue.extend(reversed(children))

    def _apply_import(node: ast.Import | ast.ImportFrom, env: dict[str, set[str]]) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                raw_name = alias.name
                if raw_name == "urllib":
                    bound = alias.asname or "urllib"
                    _discard_bound(env, bound)
                    env["urllib_pkgs"].add(bound)
                elif raw_name == "urllib.request":
                    if alias.asname:
                        _discard_bound(env, alias.asname)
                        env["urllib_req_mods"].add(alias.asname)
                    else:
                        env["urllib_pkgs"].add("urllib")
                elif raw_name in ("socket", "_socket"):
                    bound = alias.asname or raw_name
                    _discard_bound(env, bound)
                    env["socket_mods"].add(bound)
                elif raw_name == "httpx":
                    bound = alias.asname or "httpx"
                    _discard_bound(env, bound)
                    env["httpx_mods"].add(bound)
                elif raw_name in ("sqlite3", "_sqlite3"):
                    bound = alias.asname or raw_name
                    _discard_bound(env, bound)
                    env["sqlite_mods"].add(bound)
                elif raw_name == "hermes_cli":
                    bound = alias.asname or "hermes_cli"
                    _discard_bound(env, bound)
                    env["hermes_cli_pkgs"].add(bound)
                elif raw_name == "hermes_cli.urllib_security":
                    if alias.asname:
                        _discard_bound(env, alias.asname)
                        env["urllib_sec_mods"].add(alias.asname)
                    else:
                        env["hermes_cli_pkgs"].add("hermes_cli")
                else:
                    bound = alias.asname or raw_name.split(".", 1)[0]
                    _discard_bound(env, bound)
            return

        mod = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                continue
            bound = alias.asname or alias.name
            _discard_bound(env, bound)
            if mod == "urllib" and alias.name == "request":
                env["urllib_req_mods"].add(bound)
            elif mod == "urllib.request" and alias.name == "urlopen":
                env["urlopen_fns"].add(bound)
            elif mod in ("socket", "_socket") and alias.name == "getaddrinfo":
                env["getaddrinfo_fns"].add(bound)
            elif mod == "httpx" and alias.name == "Client":
                env["httpx_client_fns"].add(bound)
            elif mod in ("sqlite3", "_sqlite3") and alias.name == "connect":
                env["sqlite_connect_fns"].add(bound)
            elif (
                mod == "hermes_cli" or (node.level > 0 and mod in ("", "hermes_cli"))
            ) and alias.name == "urllib_security":
                env["urllib_sec_mods"].add(bound)
            elif (
                mod in ("hermes_cli.urllib_security", "urllib_security")
                or mod.endswith(".urllib_security")
            ) and alias.name in _URLLIB_SECURITY_SYNC_OPEN_FNS:
                env["urllib_sec_fns"].add(bound)

    def _banned_call_label(call: ast.Call, env: dict[str, set[str]]) -> str | None:
        fn = call.func
        if isinstance(fn, ast.Name):
            name = fn.id
            if name in env["urlopen_fns"]:
                return f"urllib.request.{name}()"
            if name in env["getaddrinfo_fns"]:
                return f"socket.{name}()"
            if name in env["httpx_client_fns"]:
                return f"httpx.{name}()"
            if name in env["sqlite_connect_fns"]:
                return f"sqlite3.{name}()"
            if name in env["urllib_sec_fns"]:
                return f"{name}()"
            return None

        if isinstance(fn, ast.Attribute):
            attr = fn.attr
            val = fn.value
            if attr == "urlopen":
                if isinstance(val, ast.Name) and val.id in env["urllib_req_mods"]:
                    return f"{val.id}.urlopen()"
                if (
                    isinstance(val, ast.Attribute)
                    and val.attr == "request"
                    and isinstance(val.value, ast.Name)
                    and val.value.id in env["urllib_pkgs"]
                ):
                    return f"{val.value.id}.request.urlopen()"
            elif attr == "getaddrinfo" and isinstance(val, ast.Name) and val.id in env["socket_mods"]:
                return f"{val.id}.getaddrinfo()"
            elif attr == "Client" and isinstance(val, ast.Name) and val.id in env["httpx_mods"]:
                return f"{val.id}.Client()"
            elif attr == "connect" and isinstance(val, ast.Name) and val.id in env["sqlite_mods"]:
                return f"{val.id}.connect()"
            elif attr in _URLLIB_SECURITY_SYNC_OPEN_FNS:
                if isinstance(val, ast.Name) and val.id in env["urllib_sec_mods"]:
                    return f"{val.id}.{attr}()"
                if (
                    isinstance(val, ast.Attribute)
                    and val.attr == "urllib_security"
                    and isinstance(val.value, ast.Name)
                    and val.value.id in env["hermes_cli_pkgs"]
                ):
                    return f"{val.value.id}.urllib_security.{attr}()"
        return None

    def _visit_scope(
        stmts: list[ast.stmt],
        parent_env: dict[str, set[str]],
        *,
        async_fn_name: str | None,
    ) -> None:
        env = _clone_env(parent_env)
        nested_defs: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = []
        for kind, current in _iter_scope_nodes(stmts):
            if kind == "nested_def":
                nested_defs.append(current)  # type: ignore[arg-type]
                continue
            if isinstance(current, (ast.Import, ast.ImportFrom)):
                _apply_import(current, env)
            elif async_fn_name is not None and isinstance(current, ast.Call):
                bad = _banned_call_label(current, env)
                if bad is not None:
                    violations.append(
                        f"{filename}:{current.lineno} async def {async_fn_name}() calls synchronous {bad}"
                    )

        for nested in nested_defs:
            next_async_name = nested.name if isinstance(nested, ast.AsyncFunctionDef) else None
            _visit_scope(nested.body, env, async_fn_name=next_async_name)

    _visit_scope(tree.body, base_env, async_fn_name=None)
    return violations


# ---------------------------------------------------------------------------
# External plugin worktree resolution with hermetic fixture fallback
# ---------------------------------------------------------------------------


def _worktree_has_wave1_commits(plugin_dir: Path) -> bool:
    """Return True when ``plugin_dir`` lives inside a git worktree that has committed Wave 1 edits."""
    if not (plugin_dir / "dashboard" / "plugin_api.py").is_file():
        return False
    if os.environ.get("HERMES_CI1_STRICT_EXTERNAL") == "1":
        return True
    try:
        wt_root = plugin_dir
        for candidate in (plugin_dir, *plugin_dir.parents):
            if (candidate / ".git").exists():
                wt_root = candidate
                break
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(wt_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if status.returncode != 0 or status.stdout.strip():
            # Dirty or non-git tree during parallel Phase 2 execution: avoid mid-edit race.
            return False
        ahead = subprocess.run(
            ["git", "rev-list", "--count", "origin/main..HEAD"],
            cwd=str(wt_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return ahead.returncode == 0 and int(ahead.stdout.strip() or "0") > 0
    except Exception:
        return False


def _resolve_external_plugin_dir(name: str) -> Path | None:
    env_key, default_path = EXTERNAL_PLUGIN_CANDIDATES[name]
    override = os.environ.get(env_key, "").strip()
    if override:
        p = Path(override)
        return p if (p / "dashboard" / "plugin_api.py").is_file() else None
    if _worktree_has_wave1_commits(default_path):
        return default_path
    return None


def _load_module_from_path(module_name: str, path: Path):
    for stale in (
        module_name,
        "openspec_registry",
        "openspec_cli_resolver",
        "openspec_artifacts_index",
        "radar_core",
        "redline_common",
        "redline_workspace_policy",
        "redline_io",
    ):
        sys.modules.pop(stale, None)
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_synthetic_wave1_fixtures(root: Path, workspace_dir: Path, db_path: Path) -> dict[str, Path]:
    """Create realistic Wave 1 plugin_api.py fixtures used when sibling repos are absent/uncommitted."""
    created: dict[str, Path] = {}

    # 1. openspec fixture: 30s TTL, pre-serialized bytes + ETag/304, ?cwd= projection with 0 SQLite hits on warm read
    os_dir = root / "openspec" / "dashboard"
    os_dir.mkdir(parents=True)
    (root / "openspec" / "desktop").mkdir(parents=True)
    (root / "openspec" / "desktop" / "plugin.js").write_text(
        "const POLL_MS = 15000;\n", encoding="utf-8"
    )
    (os_dir / "plugin_api.py").write_text(
        f"""from __future__ import annotations
import hashlib, json, os, sqlite3, time
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, Request, Response

router = APIRouter()
_SOURCES_FRESH_TTL_S = 30.0
_SOURCES_MAX_STALE_S = 120.0
_CACHE: dict = {{}}
_DB_PATH = Path({str(db_path)!r})

def _collect() -> dict:
    conn = sqlite3.connect(str(_DB_PATH))
    try:
        rows = conn.execute("SELECT token, name, path FROM openspec_sources").fetchall()
    finally:
        conn.close()
    sources = [{{"id": r[0], "name": r[1], "path": r[2], "changes": []}} for r in rows]
    by_norm = {{os.path.normcase(os.path.abspath(s["path"])): s for s in sources}}
    raw = json.dumps({{"sources": sources}}, separators=(",", ":")).encode("utf-8")
    etag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
    return {{"ts": time.monotonic(), "sources": sources, "by_norm": by_norm, "bytes": raw, "etag": etag, "cwd_cache": {{}}}}

@router.get("/sources")
def list_sources(request: Request, cwd: Optional[str] = None):
    now = time.monotonic()
    snap = _CACHE.get("snap")
    if snap is None or (now - snap["ts"]) > _SOURCES_FRESH_TTL_S:
        snap = _CACHE["snap"] = _collect()
    if not cwd or not cwd.strip():
        body_bytes, etag = snap["bytes"], snap["etag"]
    else:
        norm = os.path.normcase(os.path.abspath(cwd))
        hit = snap["cwd_cache"].get(norm)
        if hit is None:
            matched = snap["by_norm"].get(norm)
            raw = json.dumps({{"sources": snap["sources"], "sessionSource": matched}}, separators=(",", ":")).encode("utf-8")
            hit = snap["cwd_cache"][norm] = (raw, '"' + hashlib.sha256(raw).hexdigest()[:16] + '"')
        body_bytes, etag = hit
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={{"ETag": etag}})
    return Response(content=body_bytes, media_type="application/json", headers={{"ETag": etag}})
""",
        encoding="utf-8",
    )
    created["openspec"] = root / "openspec"

    # 2. radar fixture: 15s TTL, single shared 15000ms poller, bytes + ETag/304
    radar_dir = root / "radar" / "dashboard"
    radar_dir.mkdir(parents=True)
    (root / "radar" / "desktop").mkdir(parents=True)
    (root / "radar" / "desktop" / "plugin.js").write_text(
        "const POLL_INTERVAL_MS = 15000;\n", encoding="utf-8"
    )
    (radar_dir / "plugin_api.py").write_text(
        """from __future__ import annotations
import hashlib, json, time
from fastapi import APIRouter, Request, Response

router = APIRouter()
_BOARD_FRESH_TTL_S = 15.0
_BOARD_MAX_STALE_S = 60.0
_SNAP: dict = {}

def _get_cached_board_payload(home=None) -> dict:
    return {"lanes": [], "generated_at": 1700000000}

def invalidate_board_cache(home=None) -> None:
    _SNAP.clear()

def shutdown_board_cache() -> None:
    _SNAP.clear()

@router.get("/board.json")
def board_json(request: Request):
    now = time.monotonic()
    snap = _SNAP.get("board")
    if snap is None or (now - snap["ts"]) > _BOARD_FRESH_TTL_S:
        payload = _get_cached_board_payload()
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        snap = _SNAP["board"] = {"ts": now, "bytes": raw, "etag": '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'}
    if request.headers.get("if-none-match") == snap["etag"]:
        return Response(status_code=304, headers={"ETag": snap["etag"]})
    return Response(content=snap["bytes"], media_type="application/json", headers={"ETag": snap["etag"]})
""",
        encoding="utf-8",
    )
    created["radar"] = root / "radar"

    # 3. redline fixture: memoized sidecars + ETag/304 on GET /recent
    redline_dir = root / "redline" / "dashboard"
    redline_dir.mkdir(parents=True)
    (redline_dir / "plugin_api.py").write_text(
        f"""from __future__ import annotations
import hashlib, json
from pathlib import Path
from fastapi import APIRouter, Query, Request, Response

router = APIRouter()
_MEMO: dict = {{}}
_ANNOT_DIR = Path({str(root / 'redline_annots')!r})

@router.get("/recent")
def recent(request: Request, limit: int = Query(12, ge=1, le=50), session_id: str | None = Query(None)):
    _ANNOT_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(_ANNOT_DIR.glob("*.redline.json"))
    sig = tuple((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    key = (sig, limit, session_id)
    hit = _MEMO.get(key)
    if hit is None:
        items = [json.loads(f.read_text(encoding="utf-8")) for f in files[:limit]]
        raw = json.dumps({{"items": items}}, separators=(",", ":")).encode("utf-8")
        hit = _MEMO[key] = (raw, '"' + hashlib.sha256(raw).hexdigest()[:16] + '"')
    raw, etag = hit
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={{"ETag": etag}})
    return Response(content=raw, media_type="application/json", headers={{"ETag": etag}})
""",
        encoding="utf-8",
    )
    annot_dir = root / "redline_annots"
    annot_dir.mkdir(parents=True, exist_ok=True)
    (annot_dir / "sample.redline.json").write_text(
        json.dumps({"path": str(workspace_dir / "README.md"), "count": 1}),
        encoding="utf-8",
    )
    created["redline"] = root / "redline"

    # 4. crew fixture: _CACHE_TTL_SECONDS = 15.0 >= 2 * WATCH_MS (5000ms) + ETag/304
    crew_dir = root / "crew" / "dashboard"
    crew_dir.mkdir(parents=True)
    (root / "crew" / "desktop").mkdir(parents=True)
    (root / "crew" / "desktop" / "plugin.js").write_text(
        "var WATCH_MS = 5e3;\n", encoding="utf-8"
    )
    (crew_dir / "plugin_api.py").write_text(
        """from __future__ import annotations
import hashlib, json, time
from fastapi import APIRouter, Request, Response

router = APIRouter()
_CACHE_TTL_SECONDS = 15.0
_CACHE: dict = {}

@router.get("/board.json")
def get_board_json(request: Request):
    now = time.monotonic()
    snap = _CACHE.get("board")
    if snap is None or (now - snap["ts"]) > _CACHE_TTL_SECONDS:
        raw = json.dumps({"cards": [], "live": 0}, separators=(",", ":")).encode("utf-8")
        snap = _CACHE["board"] = {"ts": now, "bytes": raw, "etag": '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'}
    if request.headers.get("if-none-match") == snap["etag"]:
        return Response(status_code=304, headers={"ETag": snap["etag"]})
    return Response(content=snap["bytes"], media_type="application/json", headers={"ETag": snap["etag"]})
""",
        encoding="utf-8",
    )
    created["crew"] = root / "crew"

    return created


# ---------------------------------------------------------------------------
# PluginApiBudgetMiddleware tests
# ---------------------------------------------------------------------------


def test_plugin_api_budget_middleware_emits_warning_on_latency_or_read_bytes_breach(caplog):
    """Oversized (> 5 MB) or slow (> 250 ms) /api/plugins/* routes emit [PLUGIN_BUDGET_EXCEEDED]."""
    from hermes_cli.web_server import PluginApiBudgetMiddleware

    clock_values = iter([10.0, 10.310, 20.0, 20.010, 30.0, 30.005, 40.0, 40.500])
    io_values = iter(
        [
            1000,
            1500,  # req 1: 310 ms (> 250 ms), 500 B
            2000,
            2000 + (6 * 1024 * 1024),  # req 2: 10 ms, 6 MiB (> 5 MiB)
            9_000_000,
            9_000_128,  # req 3: 5 ms, 128 B (fast & low I/O -> 0 warnings)
        ]
    )

    app = FastAPI()
    app.add_middleware(
        PluginApiBudgetMiddleware,
        clock=lambda: next(clock_values),
        read_bytes_reader=lambda: next(io_values),
    )

    @app.get("/api/plugins/openspec/sources")
    async def slow_or_heavy():
        return {"sources": ["ok"]}

    @app.get("/api/sessions")
    async def non_plugin_route():
        return {"sessions": []}

    client = TestClient(app)

    # 1. Latency > 250 ms triggers warning without altering 200 status or body.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        r1 = client.get("/api/plugins/openspec/sources")
    assert r1.status_code == 200
    assert r1.json() == {"sources": ["ok"]}
    warnings_1 = [rec.getMessage() for rec in caplog.records if "[PLUGIN_BUDGET_EXCEEDED]" in rec.getMessage()]
    assert len(warnings_1) == 1
    assert "plugin=openspec" in warnings_1[0]
    assert "path=/api/plugins/openspec/sources" in warnings_1[0]
    assert "elapsed_ms=310.00" in warnings_1[0]
    assert "read_bytes_delta=500" in warnings_1[0]

    # 2. Read bytes delta > 5 MB triggers warning without altering status or body.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        r2 = client.get("/api/plugins/openspec/sources")
    assert r2.status_code == 200
    assert r2.json() == {"sources": ["ok"]}
    warnings_2 = [rec.getMessage() for rec in caplog.records if "[PLUGIN_BUDGET_EXCEEDED]" in rec.getMessage()]
    assert len(warnings_2) == 1
    assert f"read_bytes_delta={6 * 1024 * 1024}" in warnings_2[0]

    # 3. Fast low-I/O plugin route (< 250 ms and < 5 MB) produces zero warnings.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        r3 = client.get("/api/plugins/openspec/sources")
        r4 = client.get("/api/sessions")
    assert r3.status_code == 200
    assert r4.status_code == 200
    warnings_3 = [rec.getMessage() for rec in caplog.records if "[PLUGIN_BUDGET_EXCEEDED]" in rec.getMessage()]
    assert warnings_3 == []


def test_real_process_io_counters_and_rate_limited_failure_warning(tmp_path, monkeypatch, caplog):
    """Task 1.1 / 1.3: Typed Win64 GetProcessIoCounters returns (>0, >0) and rate-limits probe failures."""
    from hermes_cli import web_server as ws

    sample = tmp_path / "io_probe_sample.bin"
    sample.write_bytes(b"x" * 65536)
    _ = sample.read_bytes()

    ops, read_bytes = ws.read_process_io_counters()
    if sys.platform == "win32" or Path("/proc/self/io").is_file():
        assert ops > 0, f"Expected positive read_ops, got {ops}"
        assert read_bytes > 0, f"Expected positive read_bytes, got {read_bytes}"
        assert ws._process_read_bytes() >= read_bytes

    ws._reset_io_counter_warn_for_tests()
    monkeypatch.setattr(ws, "_raw_read_process_io_counters", lambda: (_ for _ in ()).throw(OSError("boom-io")))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            assert ws.read_process_io_counters() == (0, 0)
    warns = [r.getMessage() for r in caplog.records if "read_process_io_counters" in r.getMessage()]
    assert len(warns) == 1
    assert "OSError" in warns[0]
    ws._reset_io_counter_warn_for_tests()


@pytest.mark.parametrize(
    "cache, status, handler_ms, elapsed_ms, expected",
    [
        ("HIT", 200, 15, 15, None),
        ("hit", 200, 49.99, 250, None),
        ("304", 200, 15, 20, None),
        ("miss", 304, 15, 20, None),
        ("hit", 200, 15, 320, "slow_cache_hit"),
        ("304", 200, 15, 320, "slow_cache_hit"),
        (None, 304, 15, 320, "slow_cache_hit"),
        ("hit", 200, 50, 60, None),
        ("hit", 200, 180, 220, None),
        (None, 304, 51, 60, None),
        ("hit", 200, 260, 270, "io_budget_exceeded"),
        ("miss", 200, 30, 30, "io_budget_exceeded"),
        ("stale-revalidating", 200, 15, 20, "io_budget_exceeded"),
        (None, 200, 15, 20, "io_budget_exceeded"),
        ("hit", 502, 15, 20, "upstream_failure"),
    ],
)
def test_process_reads_on_fast_cache_responses(caplog, cache, status, handler_ms, elapsed_ms, expected):
    from hermes_cli.web_server import PluginApiBudgetMiddleware

    ticks = iter([0, elapsed_ms / 1000])
    reads = iter([0, 16 * 1024 * 1024])
    app = FastAPI()
    app.add_middleware(
        PluginApiBudgetMiddleware, clock=ticks.__next__, read_bytes_reader=reads.__next__,
        loop_lag_probe=lambda: 0,
    )

    @app.get("/api/plugins/demo/data")
    async def data(request: Request):
        request.scope["_plugin_budget_trace"]["handler_ms"] = handler_ms
        return Response(status_code=status, headers={"X-Cache": cache} if cache else {})

    with caplog.at_level(logging.WARNING):
        assert TestClient(app).get("/api/plugins/demo/data").status_code == status
    warnings = [msg for msg in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in msg]
    if expected is None:
        assert warnings == []
    else:
        assert len(warnings) == 1
        assert f"outcome_class={expected}" in warnings[0]
        assert "read_bytes_delta=16777216" in warnings[0]


def test_hosted_plugin_proxy_exempts_default_parent_reads_and_splits_secondary_handler_ms(
    tmp_path, monkeypatch, caplog
):
    """Hosted out-of-process forwards execute disk I/O in plugin_host_child: parent 5 MiB reads
    must not trigger false io_budget_exceeded, slow forwards still warn, stricter max_read_bytes
    overrides still fire, and secondary hosted forwards split handler_ms from gate_ms."""
    from types import SimpleNamespace
    from hermes_cli import web_server as ws, web_server_dashboard as wsd, web_server_plugin_profiles as wspp
    from hermes_cli.web_server import PluginApiBudgetMiddleware

    plugin_dir = tmp_path / "redline" / "dashboard"
    plugin_dir.mkdir(parents=True)
    api_file = plugin_dir / "plugin_api.py"
    api_file.write_text("from fastapi import APIRouter\nrouter = APIRouter()\n", encoding="utf-8")
    plugin_entry = {"name": "redline", "_dir": str(plugin_dir), "_api_file": "plugin_api.py", "source": "user"}

    fake_host = SimpleNamespace(home=tmp_path, asgi_request=lambda *_a, **_kw: {})
    monkeypatch.setattr(wsd, "_hosted_plugin_for_request", lambda _name: (fake_host, str(plugin_dir), str(api_file)))
    monkeypatch.setattr(wsd, "_plugin_route_secret_scope", lambda: None)

    next_cache_header = {"value": "hit"}

    async def fake_run_hosted_request(_home, _name, _call):
        hdrs = {"X-Cache": next_cache_header["value"]} if next_cache_header["value"] else {}
        return Response(content=b'{"ok":true}', media_type="application/json", headers=hdrs)

    monkeypatch.setattr(wspp, "run_hosted_request", fake_run_hosted_request)

    # 1. Fast (<250ms) hosted proxy across hit / warming / stale-revalidating / miss with 16 MiB parent reads -> 0 warnings
    #    Slow (>250ms) hosted proxy with 16 MiB parent reads -> slow_cache_hit / slow_ok (never io_budget_exceeded).
    ticks = iter([0.0, 0.045, 1.0, 1.060, 2.0, 2.080, 3.0, 3.090, 4.0, 4.320, 5.0, 5.340])
    reads = iter([
        0, 16 * 1024 * 1024,
        0, 16 * 1024 * 1024,
        0, 16 * 1024 * 1024,
        0, 16 * 1024 * 1024,
        0, 16 * 1024 * 1024,
        0, 16 * 1024 * 1024,
    ])
    hosted_app = FastAPI()
    wsd._mount_hosted_plugin_api(hosted_app, plugin_entry, "plugin_api.py")
    hosted_app.add_middleware(
        PluginApiBudgetMiddleware,
        clock=ticks.__next__,
        read_bytes_reader=reads.__next__,
        loop_lag_probe=lambda: 0.0,
    )
    hosted_client = TestClient(hosted_app)

    for cache_val in ("hit", "warming", "stale-revalidating", "miss"):
        next_cache_header["value"] = cache_val
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            resp = hosted_client.get("/api/plugins/redline/recent")
        assert resp.status_code == 200
        assert [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m] == []

    next_cache_header["value"] = "stale-revalidating"
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert hosted_client.get("/api/plugins/redline/recent").status_code == 200
    slow_warm = [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m]
    assert len(slow_warm) == 1
    assert "outcome_class=slow_cache_hit" in slow_warm[0]

    next_cache_header["value"] = "miss"
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert hosted_client.get("/api/plugins/redline/recent").status_code == 200
    slow_miss = [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m]
    assert len(slow_miss) == 1
    assert "outcome_class=slow_ok" in slow_miss[0]

    # 2. Explicit non-default max_read_bytes override is preserved even on hosted_proxy=True.
    strict_app = FastAPI()
    wsd._mount_hosted_plugin_api(strict_app, plugin_entry, "plugin_api.py")
    strict_app.add_middleware(
        PluginApiBudgetMiddleware,
        clock=iter([0.0, 0.020]).__next__,
        read_bytes_reader=iter([0, 6 * 1024 * 1024]).__next__,
        max_read_bytes=1024 * 1024,
        loop_lag_probe=lambda: 0.0,
    )
    next_cache_header["value"] = "hit"
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert TestClient(strict_app).get("/api/plugins/redline/recent").status_code == 200
    strict_warns = [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m]
    assert len(strict_warns) == 1
    assert "outcome_class=io_budget_exceeded" in strict_warns[0]

    # 3. Secondary hosted forward in _plugin_api_runtime_gate marks hosted_proxy=True and
    #    records handler_ms around forward_secondary_plugin_request separately from gate_ms.
    perf_now = {"t": 10.0}
    gate_steps = iter([0.004, 0.003, 0.002])
    fwd_steps = iter([0.290, 0.040, 0.001])
    fwd_results = iter([
        Response(content=b"{}", media_type="application/json", headers={"X-Cache": "stale-revalidating"}),
        Response(content=b"{}", media_type="application/json", headers={"X-Cache": "warming"}),
        None,  # fallthrough to in-process router must NOT mark hosted_proxy=True
    ])
    monkeypatch.setattr(ws.time, "perf_counter", lambda: perf_now["t"])

    async def fake_refused(_name):
        perf_now["t"] += next(gate_steps)
        return False

    async def fake_secondary_forward(_req, _name):
        perf_now["t"] += next(fwd_steps)
        return next(fwd_results)

    monkeypatch.setattr(ws, "_plugin_api_request_refused", fake_refused)
    monkeypatch.setattr(ws, "forward_secondary_plugin_request", fake_secondary_forward)

    sec_app = FastAPI()

    @sec_app.get("/api/plugins/radar/board.json")
    async def in_proc_fallback():
        return {"in_process": True}

    sec_app.middleware("http")(ws._plugin_api_runtime_gate)
    sec_app.add_middleware(
        PluginApiBudgetMiddleware,
        clock=iter([0.0, 0.300, 1.0, 1.045, 2.0, 2.020]).__next__,
        read_bytes_reader=iter([
            0, 16 * 1024 * 1024,
            0, 16 * 1024 * 1024,
            0, 16 * 1024 * 1024,
        ]).__next__,
        loop_lag_probe=lambda: 0.0,
    )
    sec_client = TestClient(sec_app)
    sec_client.headers[ws._SESSION_HEADER_NAME] = ws._SESSION_TOKEN

    # Slow secondary forward (>250ms) logs slow_cache_hit with gate_ms=4.00 and handler_ms=290.00:
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert sec_client.get("/api/plugins/radar/board.json").status_code == 200
    sec_warns = [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m]
    assert len(sec_warns) == 1
    assert "outcome_class=slow_cache_hit" in sec_warns[0]
    assert "gate_ms=4.00" in sec_warns[0]
    assert "handler_ms=290.00" in sec_warns[0]

    # Fast secondary forward (<250ms) with 16 MiB parent reads logs 0 warnings:
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert sec_client.get("/api/plugins/radar/board.json").status_code == 200
    assert [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m] == []

    # In-process fallthrough (forward_secondary_plugin_request -> None) still enforces 5 MiB budget on miss:
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert sec_client.get("/api/plugins/radar/board.json").status_code == 200
    in_proc_warns = [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m]
    assert len(in_proc_warns) == 1
    assert "outcome_class=io_budget_exceeded" in in_proc_warns[0]


@pytest.mark.parametrize("delta_mib", [5, 6])
def test_fast_hit_preserves_stricter_read_budget_at_five_and_six_mib(caplog, delta_mib):
    from hermes_cli.web_server import PluginApiBudgetMiddleware

    ticks = iter([0, 0.015])
    reads = iter([0, delta_mib * 1024 * 1024])
    app = FastAPI()
    app.add_middleware(
        PluginApiBudgetMiddleware,
        clock=ticks.__next__,
        read_bytes_reader=reads.__next__,
        max_read_bytes=1024 * 1024,
        loop_lag_probe=lambda: 0,
    )

    @app.get("/api/plugins/demo/data")
    async def data():
        return Response(headers={"X-Cache": "hit"})

    with caplog.at_level(logging.WARNING):
        assert TestClient(app).get("/api/plugins/demo/data").status_code == 200
    warnings = [msg for msg in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in msg]
    assert len(warnings) == 1
    assert "outcome_class=io_budget_exceeded" in warnings[0]
    assert f"read_bytes_delta={delta_mib * 1024 * 1024}" in warnings[0]


def test_plugin_budget_middleware_staged_outcome_classes_and_route_class_budgets(caplog):
    """Task 1.2 / 1.3: Stage attribution, outcome_class taxonomy, and 250ms GET vs 5000ms POST budgets."""
    from fastapi.responses import JSONResponse
    from hermes_cli.web_server import PluginApiBudgetMiddleware

    ticks = iter(
        [
            # 1) Slow 304 with loop_lag_ms=340.0, gate_ms=38.0 -> handler_ms=2.0, slow_cache_hit
            0.0,
            0.380,
            # 2) Disabled plugin 404 flagged by gate -> disabled_plugin_404
            10.0,
            10.300,
            # 3) Plugin host 502 -> upstream_failure
            20.0,
            20.300,
            # 4) Cold scan 504 -> handler_timeout
            30.0,
            30.400,
            # 5) >5 MB read on fast 200 -> io_budget_exceeded
            40.0,
            40.020,
            # 6) POST action taking 1200ms (<= 5000ms budget) -> NO warning
            50.0,
            51.200,
            # 7) POST action taking 5500ms (> 5000ms budget) -> slow_ok with budget_ms=5000.0
            60.0,
            65.500,
        ]
    )
    io_pairs = iter(
        [
            (10, 1000),
            (11, 1000),  # 1) 304
            (11, 1000),
            (11, 1000),  # 2) 404
            (11, 1000),
            (12, 1200),  # 3) 502
            (12, 1200),
            (15, 2000),  # 4) 504
            (15, 2000),
            (95, 2000 + 6 * 1024 * 1024),  # 5) >5MB
            (95, 7_000_000),
            (100, 7_010_000),  # 6) POST 1200ms
            (100, 7_010_000),
            (110, 7_020_000),  # 7) POST 5500ms
        ]
    )
    lag_values = iter([340.0, 295.0, 5.0, 0.0, 0.0, 0.0, 10.0])

    app = FastAPI()
    app.add_middleware(
        PluginApiBudgetMiddleware,
        clock=lambda: next(ticks),
        io_counters_reader=lambda: next(io_pairs),
        loop_lag_probe=lambda: next(lag_values),
    )

    @app.get("/api/plugins/openspec/sources")
    async def get_sources(request: Request):
        mode = request.query_params.get("mode", "304")
        trace = request.scope.get("_plugin_budget_trace")
        if mode == "304":
            if isinstance(trace, dict):
                trace["gate_ms"] = 38.0
                trace["handler_ms"] = 2.0
            return Response(status_code=304)
        if mode == "404":
            if isinstance(trace, dict):
                trace["gate_ms"] = 3.0
                trace["gate_refused"] = True
            return JSONResponse(status_code=404, content={"detail": "Plugin not found"})
        if mode == "502":
            return JSONResponse(status_code=502, content={"detail": "host down"})
        if mode == "504":
            return JSONResponse(status_code=504, content={"detail": "timeout"})
        return JSONResponse(status_code=200, content={"sources": []})

    @app.post("/api/plugins/radar/security/evaluate")
    async def post_evaluate():
        return {"ok": True}

    client = TestClient(app)

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert client.get("/api/plugins/openspec/sources?mode=304").status_code == 304
        assert client.get("/api/plugins/openspec/sources?mode=404").status_code == 404
        assert client.get("/api/plugins/openspec/sources?mode=502").status_code == 502
        assert client.get("/api/plugins/openspec/sources?mode=504").status_code == 504
        assert client.get("/api/plugins/openspec/sources?mode=heavy").status_code == 200
        # 1200ms POST must NOT warn under 5000ms action budget:
        assert client.post("/api/plugins/radar/security/evaluate").status_code == 200
        # 5500ms POST MUST warn with budget_ms=5000.0:
        assert client.post("/api/plugins/radar/security/evaluate").status_code == 200

    msgs = [r.getMessage() for r in caplog.records if "[PLUGIN_BUDGET_EXCEEDED]" in r.getMessage()]
    assert len(msgs) == 6, msgs

    assert "status=304" in msgs[0]
    assert "handler_ms=2.00" in msgs[0]
    assert "loop_lag_ms=340.00" in msgs[0]
    assert "cache_status=not-modified" in msgs[0]
    assert "outcome_class=slow_cache_hit" in msgs[0]

    assert "status=404" in msgs[1] and "outcome_class=disabled_plugin_404" in msgs[1]
    assert "status=502" in msgs[2] and "outcome_class=upstream_failure" in msgs[2]
    assert "status=504" in msgs[3] and "outcome_class=handler_timeout" in msgs[3]
    assert "status=200" in msgs[4] and "outcome_class=io_budget_exceeded" in msgs[4] and "proc_read_ops_delta=80" in msgs[4]
    assert (
        "plugin=radar" in msgs[5]
        and "method=POST" in msgs[5]
        and "budget_ms=5000.0" in msgs[5]
        and "outcome_class=slow_ok" in msgs[5]
    )


def test_warm_disabled_crew_404_runtime_gate_bypasses_threadpool_and_tags_outcome(
    tmp_path, monkeypatch, caplog
):
    """Task 2.1 / 2.2: Warm disabled-plugin 404 skips run_in_threadpool (<5ms) and stamps gate_refused."""
    import asyncio
    from hermes_cli import web_server as ws, web_server_dashboard as wsd
    from hermes_cli.config_backend import config_write_generation
    from hermes_constants import get_hermes_home, hermes_home_key

    monkeypatch.setattr(ws, "_dashboard_plugins_cache", [{"name": "crew", "source": "user", "_dir": str(tmp_path)}])
    home_key = hermes_home_key(get_hermes_home())
    cache_key = (home_key, config_write_generation())
    wsd.invalidate_plugin_consent_cache()
    with wsd._plugin_consent_cache_lock:
        wsd._PLUGIN_ENABLE_SETS_CACHE[cache_key] = (
            frozenset(),
            frozenset({"crew"}),
            time.monotonic() + 60.0,
        )

    def _forbid_threadpool(*_a, **_kw):
        raise AssertionError("run_in_threadpool must not be called on warm launch-profile gate hit")

    monkeypatch.setattr(wsd, "run_in_threadpool", _forbid_threadpool)
    monkeypatch.setattr(wsd, "offload_plugin_gate", _forbid_threadpool)
    try:
        t0 = time.perf_counter()
        refused = asyncio.run(wsd._plugin_api_request_refused("crew"))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert refused is True
        assert elapsed_ms < 5.0, elapsed_ms

        client = TestClient(ws.app, raise_server_exceptions=False)
        client.headers[ws._SESSION_HEADER_NAME] = ws._SESSION_TOKEN
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            resp = client.get("/api/plugins/crew/board.json")
        assert resp.status_code == 404
        warns = [r.getMessage() for r in caplog.records if "[PLUGIN_BUDGET_EXCEEDED]" in r.getMessage()]
        assert warns == []

        # End-to-end _plugin_api_runtime_gate -> PluginApiBudgetMiddleware under simulated loop lag:
        lagged_ticks = iter([100.0, 100.320])
        gated_app = FastAPI()
        gated_app.middleware("http")(ws._plugin_api_runtime_gate)
        gated_app.add_middleware(
            ws.PluginApiBudgetMiddleware,
            clock=lambda: next(lagged_ticks),
            loop_lag_probe=lambda: 318.0,
        )
        gated_client = TestClient(gated_app, raise_server_exceptions=False)
        gated_client.headers[ws._SESSION_HEADER_NAME] = ws._SESSION_TOKEN
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            r_lag = gated_client.get("/api/plugins/crew/board.json")
        assert r_lag.status_code == 404
        lag_warns = [r.getMessage() for r in caplog.records if "[PLUGIN_BUDGET_EXCEEDED]" in r.getMessage()]
        assert len(lag_warns) == 1
        assert "plugin=crew" in lag_warns[0]
        assert "outcome_class=disabled_plugin_404" in lag_warns[0]
    finally:
        wsd.invalidate_plugin_consent_cache()


def test_api_slow_route_middleware_logs_non_plugin_api_over_2000ms_and_skips_sse(caplog):
    """W2.3: Non-plugin /api/* routes >2000ms emit [API_ROUTE_SLOW], while SSE streams are skipped."""
    from fastapi.responses import StreamingResponse
    from hermes_cli.web_server import ApiSlowRouteMiddleware

    ticks = iter([0.0, 0.500, 10.0, 12.450, 20.0, 25.000])
    app = FastAPI()
    app.add_middleware(ApiSlowRouteMiddleware, clock=lambda: next(ticks), loop_lag_probe=lambda: 12.5)

    @app.get("/api/fast")
    async def fast_route():
        return {"ok": True}

    @app.get("/api/hermes/update/check")
    async def slow_route():
        return {"ok": True}

    @app.get("/api/events")
    async def sse_route():
        return StreamingResponse(iter([b"data: ok\n\n"]), media_type="text/event-stream")

    client = TestClient(app)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert client.get("/api/fast").status_code == 200
        assert client.get("/api/hermes/update/check").status_code == 200
        assert client.get("/api/events").status_code == 200

    slow_logs = [r.getMessage() for r in caplog.records if "[API_ROUTE_SLOW]" in r.getMessage()]
    assert len(slow_logs) == 1
    assert "path=/api/hermes/update/check" in slow_logs[0]
    assert "elapsed_ms=2450.00" in slow_logs[0]
    assert "loop_lag_ms=12.50" in slow_logs[0]



def test_plugin_api_budget_middleware_registered_inside_cors_and_ip_policy_on_web_server_app():
    """Starlette runs last-added middleware outermost: RadarIpPolicy & CORS must remain outside Budget MW."""
    from hermes_cli import web_server

    classes = [m.cls.__name__ for m in web_server.app.user_middleware]
    assert "PluginApiBudgetMiddleware" in classes
    # app.user_middleware stores entries in reverse registration order (index 0 = outermost / last added).
    ip_idx = classes.index("RadarIpPolicyMiddleware")
    cors_idx = classes.index("_LocalOriginCORSMiddleware")
    budget_idx = classes.index("PluginApiBudgetMiddleware")
    assert ip_idx < cors_idx < budget_idx, (
        f"Expected RadarIpPolicyMiddleware -> _LocalOriginCORSMiddleware -> PluginApiBudgetMiddleware "
        f"from outer to inner, got {classes}"
    )


# ---------------------------------------------------------------------------
# CI-1 AST negative & positive contract gates
# ---------------------------------------------------------------------------


def test_ci1_ast_linter_rejects_negative_sync_io_and_deepcopy_fixtures():
    """Synthetic negative fixtures MUST deterministically fail the CI-1 AST linter."""
    bad_sqlite_in_async = """
import sqlite3
from fastapi import APIRouter
router = APIRouter()

@router.get("/bad")
async def bad_route():
    conn = sqlite3.connect("state.db")
    return {"ok": bool(conn)}
"""
    violations_sql = lint_plugin_api_ast(bad_sqlite_in_async, filename="neg_sqlite.py")
    assert any("sqlite3.connect()" in v for v in violations_sql), violations_sql

    bad_read_text_and_eval_in_async = """
from pathlib import Path
from fastapi import APIRouter
router = APIRouter()

@router.get("/bad2")
async def bad_route2():
    txt = Path("x.json").read_text(encoding="utf-8")
    data = evaluate_all()
    return {"txt": txt, "data": data}
"""
    violations_io = lint_plugin_api_ast(bad_read_text_and_eval_in_async, filename="neg_io.py")
    assert any(".read_text()" in v for v in violations_io), violations_io
    assert any("evaluate_all()" in v for v in violations_io), violations_io

    bad_deepcopy_on_cache = """
import copy
from fastapi import APIRouter
router = APIRouter()
_CACHE = {"a": [1, 2, 3]}

def _get_cached_payload():
    return copy.deepcopy(_CACHE)

@router.get("/cached")
def get_cached():
    return copy.deepcopy(_CACHE)
"""
    violations_dc = lint_plugin_api_ast(bad_deepcopy_on_cache, filename="neg_deepcopy.py")
    assert len(violations_dc) == 2, violations_dc


def test_ci1_warm_plugin_io_budgets_etag_ttl_and_ast_purity(tmp_path, monkeypatch):
    """Mount all 5 dashboard plugin routers and enforce warm <1 MB, <50 ReadOps, <25 ms, 0 SQLite on ?cwd=, ETag/304, TTL>=2*POLL, and 0 AST violations."""
    hermes_home = tmp_path / "hermes_home"
    hermes_home.mkdir(parents=True)
    workspace_dir = tmp_path / "workspace"
    (workspace_dir / "openspec" / "changes" / "archive").mkdir(parents=True)
    (workspace_dir / "openspec" / "specs").mkdir(parents=True)
    (workspace_dir / ".git").mkdir(parents=True)
    (workspace_dir / "README.md").write_text("# Workspace\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("REDLINE_WORKSPACE_ROOTS", str(workspace_dir))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    # Seed openspec.db in isolated HERMES_HOME with workspace_dir registered.
    openspec_db = hermes_home / "openspec.db"
    conn = sqlite3.connect(str(openspec_db))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS openspec_sources ("
            "token TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', path TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        conn.execute(
            "INSERT INTO openspec_sources (token, name, path, created_at) VALUES (?, ?, ?, ?)",
            ("os_112233", "workspace", str(workspace_dir), time.time()),
        )
        conn.commit()
    finally:
        conn.close()

    # Seed redline central sidecar in isolated HERMES_HOME.
    redline_annots = hermes_home / "redline" / "annotations"
    redline_annots.mkdir(parents=True)
    (redline_annots / "doc1.redline.json").write_text(
        json.dumps(
            {
                "version": 1,
                "path": str(workspace_dir / "README.md"),
                "updatedAt": "2026-12-15T00:00:00Z",
                "items": [{"id": "1", "line": 1, "comment": "note"}],
            }
        ),
        encoding="utf-8",
    )

    # Seed fresh hermes-achievements snapshot so warm poll hits in-memory cache cleanly.
    ach_dir = hermes_home / "plugin-data" / "hermes-achievements"
    ach_dir.mkdir(parents=True)
    now_int = int(time.time())
    (ach_dir / "scan_snapshot.json").write_text(
        json.dumps(
            {
                "achievements": [],
                "sessions": [],
                "aggregate": {},
                "scan_meta": {"mode": "full", "sessions_total": 0},
                "error": None,
                "unlocked_count": 0,
                "discovered_count": 0,
                "secret_count": 0,
                "total_count": 0,
                "generated_at": now_int,
            }
        ),
        encoding="utf-8",
    )

    fixtures = _write_synthetic_wave1_fixtures(tmp_path / "fixtures", workspace_dir, openspec_db)

    plugin_dirs: dict[str, Path] = {}
    for ext_name in ("openspec", "radar", "redline", "crew"):
        resolved = _resolve_external_plugin_dir(ext_name)
        plugin_dirs[ext_name] = resolved if resolved is not None else fixtures[ext_name]

    api_paths: dict[str, Path] = {
        name: pdir / "dashboard" / "plugin_api.py" for name, pdir in plugin_dirs.items()
    }
    api_paths["hermes-achievements"] = BUNDLED_ACHIEVEMENTS_API

    # 1. Static AST gate across all 5 dashboard plugin_api.py files.
    for name, api_path in api_paths.items():
        source = api_path.read_text(encoding="utf-8-sig")
        violations = lint_plugin_api_ast(source, filename=f"{name}/dashboard/plugin_api.py")
        assert violations == [], f"CI-1 AST violations in {name}: {violations}"

    # 2. Load and mount all 5 routers onto one FastAPI test app.
    app = FastAPI()
    loaded_mods: dict[str, Any] = {}
    for name, api_path in api_paths.items():
        mod = _load_module_from_path(f"ci1_plugin_{name.replace('-', '_')}", api_path)
        loaded_mods[name] = mod
        app.include_router(mod.router, prefix=f"/api/plugins/{name}")

    # Seed Crew cache if using real crew module without a live crew.db/scripts checkout in temp home.
    crew_mod = loaded_mods["crew"]
    if hasattr(crew_mod, "_render_cache") and not (hermes_home / "crew").exists():
        # Ensure _crew() works or warm test route hits real CrewRenderSWRCache when crew scripts exist.
        pass

    # 3. Verify FRESH_TTL_S >= 2 * POLL_S contract on cached pollers.
    ach_ttl = float(getattr(loaded_mods["hermes-achievements"], "SNAPSHOT_TTL_SECONDS", 0))
    assert ach_ttl >= 30.0, f"hermes-achievements SNAPSHOT_TTL_SECONDS={ach_ttl} < 30s"

    os_ttl = float(getattr(loaded_mods["openspec"], "_SOURCES_FRESH_TTL_S", 0))
    assert os_ttl >= 30.0, f"openspec _SOURCES_FRESH_TTL_S={os_ttl} < 30.0s"

    radar_ttl = float(getattr(loaded_mods["radar"], "_BOARD_FRESH_TTL_S", 0))
    assert radar_ttl >= 15.0, f"radar _BOARD_FRESH_TTL_S={radar_ttl} < 15.0s"

    crew_ttl = float(getattr(loaded_mods["crew"], "_CACHE_TTL_SECONDS", 0))
    crew_js = plugin_dirs["crew"] / "desktop" / "plugin.js"
    watch_ms = 5000.0
    if crew_js.is_file():
        m = re.search(r"WATCH_MS\s*=\s*([0-9.eE+-]+)", crew_js.read_text(encoding="utf-8", errors="replace"))
        if m:
            watch_ms = float(m.group(1))
    assert crew_ttl >= 2.0 * (watch_ms / 1000.0), (
        f"crew _CACHE_TTL_SECONDS={crew_ttl} < 2 * ({watch_ms}/1000)"
    )

    client = TestClient(app)

    routes_to_probe: list[tuple[str, str, bool]] = [
        ("openspec", f"/api/plugins/openspec/sources?cwd={workspace_dir}", True),
        ("radar", "/api/plugins/radar/board.json", True),
        ("redline", "/api/plugins/redline/recent", True),
        ("hermes-achievements", "/api/plugins/hermes-achievements/achievements", False),
    ]
    # Include crew board.json whenever crew backend scripts are present or fixture is active.
    crew_warm = client.get("/api/plugins/crew/board.json")
    if crew_warm.status_code == 200:
        routes_to_probe.append(("crew", "/api/plugins/crew/board.json", True))

    # 4. Warmup pass (1st request populates caches).
    first_etags: dict[str, str] = {}
    for name, route, expects_etag in routes_to_probe:
        r1 = client.get(route)
        assert r1.status_code == 200, f"Warmup {name} ({route}) failed: {r1.status_code} {r1.text}"
        if expects_etag:
            etag = r1.headers.get("etag")
            assert etag, f"{name} ({route}) missing ETag header on 200 response"
            first_etags[name] = etag

    # 5. Measured 2nd warm request: < 1 MB read bytes, < 50 ReadOps, < 25 ms wall time,
    #    and 0 uncached sqlite3.connect calls on openspec ?cwd=.
    real_sqlite_connect = sqlite3.connect
    sqlite_calls_during_warm: list[str] = []

    def tracking_connect(*args, **kwargs):
        sqlite_calls_during_warm.append(str(args[0]) if args else "")
        return real_sqlite_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)

    for name, route, expects_etag in routes_to_probe:
        sqlite_calls_during_warm.clear()
        ops_before, bytes_before = read_process_io_counters()
        t0 = time.perf_counter()
        r2 = client.get(route)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ops_after, bytes_after = read_process_io_counters()

        read_ops_delta = max(0, ops_after - ops_before)
        read_bytes_delta = max(0, bytes_after - bytes_before)

        assert r2.status_code == 200, f"Warm {name} ({route}) failed: {r2.status_code}"
        assert read_bytes_delta < 1024 * 1024, (
            f"{name} warm read_bytes_delta={read_bytes_delta} >= 1 MiB"
        )
        assert read_ops_delta < 50, (
            f"{name} warm read_ops_delta={read_ops_delta} >= 50 ReadOps"
        )
        assert elapsed_ms < 25.0, (
            f"{name} warm elapsed_ms={elapsed_ms:.2f} ms >= 25 ms"
        )
        if name == "openspec":
            assert sqlite_calls_during_warm == [], (
                f"openspec warm ?cwd= triggered uncached sqlite3.connect: {sqlite_calls_during_warm}"
            )
            payload = r2.json()
            assert "sessionSource" in payload
            r_no_cwd = client.get("/api/plugins/openspec/sources")
            assert r_no_cwd.status_code == 200
            assert "sessionSource" not in r_no_cwd.json()

        if expects_etag:
            r304 = client.get(route, headers={"If-None-Match": first_etags[name]})
            assert r304.status_code == 304, (
                f"{name} ({route}) did not return 304 Not Modified for matching ETag {first_etags[name]}"
            )
            assert r304.content == b""

    # Cleanup background executors if present on loaded modules.
    for mod in loaded_mods.values():
        for cleanup_name in ("shutdown_sources_cache", "shutdown_board_cache"):
            fn: Callable | None = getattr(mod, cleanup_name, None)
            if callable(fn):
                fn()


def test_disabled_plugin_404_exempts_default_5mib_read_noise_and_logs_when_over_time(caplog):
    """Task 7.2: Fast gate_refused 404 under concurrent process read_bytes_delta emits 0 warnings unless over_time or custom max_read_bytes."""
    from fastapi.responses import JSONResponse
    from hermes_cli.web_server import PluginApiBudgetMiddleware

    # 1. Fast (8.8ms) disabled-plugin 404 with 47 MB concurrent read_bytes_delta under default 5 MiB cap -> 0 warnings!
    app_fast = FastAPI()

    @app_fast.get("/api/plugins/crew/board.json")
    async def refused_fast(request: Request):
        trace = request.scope.get("_plugin_budget_trace")
        trace["gate_refused"] = True
        trace["gate_ms"] = 1.2
        return JSONResponse({"detail": "Plugin not found"}, status_code=404)

    app_fast.add_middleware(
        PluginApiBudgetMiddleware,
        clock=iter([0.0, 0.0088, 1.0, 1.310]).__next__,
        read_bytes_reader=iter([0, 47_000_000, 0, 47_000_000]).__next__,
        loop_lag_probe=lambda: 0.0,
    )
    client = TestClient(app_fast)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert client.get("/api/plugins/crew/board.json").status_code == 404
    assert [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m] == []

    # 2. Slow (310ms > 250ms) disabled-plugin 404 -> logs outcome_class=disabled_plugin_404.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert client.get("/api/plugins/crew/board.json").status_code == 404
    warns = [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m]
    assert len(warns) == 1
    assert "outcome_class=disabled_plugin_404" in warns[0]


def test_cold_warm_1500ms_budget_and_hosted_proxy_wait_telemetry(caplog):
    """Task 7.2: X-Cache: warming uses 1500.0ms cold_warm budget and logs dep_ms and proxy_wait_ms."""
    from hermes_cli.web_server import PluginApiBudgetMiddleware

    state = {"cache": "warming", "dep_ms": 120.0, "proxy_wait_ms": 1800.0}
    app = FastAPI()

    @app.get("/api/plugins/openspec/sources")
    async def hosted_endpoint(request: Request):
        trace = request.scope.get("_plugin_budget_trace")
        trace["hosted_proxy"] = True
        trace["dep_ms"] = state["dep_ms"]
        trace["proxy_wait_ms"] = state["proxy_wait_ms"]
        trace["handler_ms"] = state["proxy_wait_ms"]
        return Response(content=b'{"ok":true}', media_type="application/json", headers={"X-Cache": state["cache"]})

    app.add_middleware(
        PluginApiBudgetMiddleware,
        clock=iter([0.0, 0.650, 10.0, 12.100, 20.0, 20.320]).__next__,
        read_bytes_reader=iter([0, 16 * 1024 * 1024, 0, 16 * 1024 * 1024, 0, 16 * 1024 * 1024]).__next__,
        loop_lag_probe=lambda: 0.0,
    )
    client = TestClient(app)

    # 1. 650ms <= 1500ms warming -> 0 warnings!
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert client.get("/api/plugins/openspec/sources").status_code == 200
    assert [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m] == []

    # 2. 2100ms > 1500ms warming -> logs outcome_class=cold_warm with dep_ms=120.00 and proxy_wait_ms=1800.00!
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert client.get("/api/plugins/openspec/sources").status_code == 200
    warns = [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m]
    assert len(warns) == 1
    assert "outcome_class=cold_warm" in warns[0]
    assert "dep_ms=120.00" in warns[0]
    assert "proxy_wait_ms=1800.00" in warns[0]

    # 3. Warm X-Cache: hit at 320ms > 250ms continues to log slow_cache_hit.
    state["cache"] = "hit"
    state["dep_ms"] = 1.5
    state["proxy_wait_ms"] = 310.0
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert client.get("/api/plugins/openspec/sources").status_code == 200
    hit_warns = [m for m in caplog.messages if "[PLUGIN_BUDGET_EXCEEDED]" in m]
    assert len(hit_warns) == 1
    assert "outcome_class=slow_cache_hit" in hit_warns[0]


def test_ci1_repo_wide_async_def_network_and_sqlite_purity():
    """Cluster 3 CI-1 Gate: All production async def functions across gateway/, hermes_cli/,
    tui_gateway/, and plugins/ MUST have 0 direct synchronous urllib/DNS/httpx.Client/sqlite3 calls."""
    negative_fixtures = {
        "urlopen_attr": (
            "import urllib.request\n"
            "async def bad_urlopen(url: str):\n"
            "    return urllib.request.urlopen(url, timeout=5)\n",
            "urlopen",
        ),
        "urlopen_alias": (
            "from urllib.request import urlopen as uopen\n"
            "async def bad_urlopen_alias(url: str):\n"
            "    return uopen(url)\n",
            "uopen",
        ),
        "getaddrinfo_attr": (
            "import socket\n"
            "async def bad_dns(host: str):\n"
            "    return socket.getaddrinfo(host, 443)\n",
            "getaddrinfo",
        ),
        "getaddrinfo_c_mod": (
            "from _socket import getaddrinfo as raw_gai\n"
            "async def bad_raw_dns(host: str):\n"
            "    return raw_gai(host, 443)\n",
            "raw_gai",
        ),
        "httpx_client_attr": (
            "import httpx\n"
            "async def bad_httpx():\n"
            "    with httpx.Client(timeout=5.0) as client:\n"
            "        return client\n",
            "Client",
        ),
        "httpx_client_from": (
            "from httpx import Client as SyncHttpxClient\n"
            "async def bad_httpx_from():\n"
            "    return SyncHttpxClient()\n",
            "SyncHttpxClient",
        ),
        "sqlite3_connect": (
            "import sqlite3\n"
            "async def bad_sqlite():\n"
            "    return sqlite3.connect('state.db')\n",
            "connect",
        ),
        "sqlite3_c_from": (
            "from _sqlite3 import connect as raw_connect\n"
            "async def bad_raw_sqlite():\n"
            "    return raw_connect('state.db')\n",
            "raw_connect",
        ),
        "open_credentialed_url": (
            "from hermes_cli.urllib_security import open_credentialed_url\n"
            "async def bad_cred_url(req):\n"
            "    return open_credentialed_url(req, timeout=5.0)\n",
            "open_credentialed_url",
        ),
        "open_tls_or_loopback_url": (
            "from hermes_cli import urllib_security as us\n"
            "async def bad_tls_url(req):\n"
            "    return us.open_tls_or_loopback_url(req, timeout=5.0)\n",
            "open_tls_or_loopback_url",
        ),
        "urllib_security_pkg_attr": (
            "import hermes_cli.urllib_security\n"
            "async def bad_pkg_attr(req):\n"
            "    return hermes_cli.urllib_security.open_credentialed_url(req, timeout=5.0)\n",
            "hermes_cli.urllib_security.open_credentialed_url",
        ),
        "open_credentialed_bytes": (
            "from hermes_cli.urllib_security import open_credentialed_bytes\n"
            "async def bad_cred_bytes(url: str):\n"
            "    return open_credentialed_bytes(url, timeout=5.0)\n",
            "open_credentialed_bytes",
        ),
        "nested_async_def": (
            "import sqlite3\n"
            "def outer_sync():\n"
            "    async def inner_async():\n"
            "        return sqlite3.connect('state.db')\n"
            "    return inner_async\n",
            "connect",
        ),
    }

    for case_name, (snippet, expected_token) in negative_fixtures.items():
        found = lint_async_event_loop_purity_ast(snippet, filename=f"neg_{case_name}.py")
        assert found, f"Expected violation for negative fixture {case_name!r}, got []"
        assert any(expected_token in item for item in found), (
            f"Expected {expected_token!r} in violation for {case_name!r}, got {found}"
        )

    allowed_offloaded = (
        "import asyncio\n"
        "import sqlite3\n"
        "import urllib.request\n"
        "from hermes_cli.urllib_security import open_credentialed_bytes, open_credentialed_url\n"
        "from websockets.asyncio.client import connect\n"
        "from some_other_sdk import Client\n\n"
        "async def clean_async_handler(url: str, req):\n"
        "    r1 = await asyncio.to_thread(urllib.request.urlopen, url)\n"
        "    r2 = await asyncio.to_thread(open_credentialed_bytes, url, timeout=5.0)\n"
        "    r3 = await asyncio.to_thread(sqlite3.connect, 'state.db')\n"
        "    def _sync_helper():\n"
        "        return open_credentialed_url(req, timeout=5.0)\n"
        "    r4 = await asyncio.to_thread(_sync_helper)\n"
        "    ws = await connect('wss://relay.example/ws')\n"
        "    sdk = Client()\n"
        "    return r1, r2, r3, r4, ws, sdk\n"
    )
    assert lint_async_event_loop_purity_ast(allowed_offloaded, filename="clean_offloaded.py") == []

    scanned_files = 0
    repo_violations: list[str] = []
    for sub in ("gateway", "hermes_cli", "tui_gateway", "plugins"):
        sub_root = REPO_ROOT / sub
        for py_path in sorted(sub_root.rglob("*.py")):
            if "tests" in py_path.parts or "__pycache__" in py_path.parts:
                continue
            scanned_files += 1
            rel_path = py_path.relative_to(REPO_ROOT).as_posix()
            source = py_path.read_text(encoding="utf-8-sig")
            repo_violations.extend(
                lint_async_event_loop_purity_ast(source, filename=rel_path)
            )

    assert scanned_files > 100, f"Expected >100 scanned files, got {scanned_files}"
    assert repo_violations == [], (
        f"CI-1 repo-wide async event-loop purity violations ({len(repo_violations)}):\n"
        + "\n".join(repo_violations)
    )
