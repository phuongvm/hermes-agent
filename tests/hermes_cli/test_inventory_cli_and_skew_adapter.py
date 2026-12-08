"""Tests for ``python -m hermes_cli.inventory`` CLI and ``SubprocessInventoryAdapter`` skew seam."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

import hermes_cli.inventory as _inventory
import hermes_cli.version_info as _version_info
import hermes_cli.web_routers.models as _rt_models
import hermes_cli.web_server_config as _web_server_config
import hermes_cli.web_server_profiles as _web_server_profiles
from gateway import code_skew as _code_skew

WORKTREE_ROOT = Path(__file__).resolve().parents[2]


def _seed_isolated_hermes_home(home: Path) -> None:
    """Seed an offline-hermetic HERMES_HOME so real CLI subprocesses make zero internet requests."""
    (home / "cache").mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "model:\n  provider: openrouter\n  default: anthropic/claude-sonnet-4.6\n",
        encoding="utf-8",
    )
    (home / "models_dev_cache.json").write_text(
        json.dumps({"openrouter": {"id": "openrouter", "name": "OpenRouter", "models": {}}}),
        encoding="utf-8",
    )
    (home / "cache" / "model_catalog.json").write_text(
        json.dumps(
            {
                "version": 1,
                "providers": {
                    "openrouter": {"models": [{"id": "anthropic/claude-sonnet-4.6"}]},
                    "nous": {"models": [{"id": "nous-hermes-3"}]},
                },
            }
        ),
        encoding="utf-8",
    )


def test_inventory_cli_emits_provenance_envelope_and_forwards_flags(monkeypatch, capsys):
    """_cli_main enters _config_profile_scope, forwards CLI flags, and emits UTF-8 provenance JSON."""
    observed: dict[str, object] = {}

    @contextlib.contextmanager
    def _fake_profile_scope(profile):
        observed["scoped_profile"] = profile
        yield None

    fake_ctx = _inventory.ConfigContext(
        current_provider="nous",
        current_model="nous-hermes-3",
        current_base_url="",
        user_providers={},
        custom_providers=[],
    )

    def _fake_load_picker_context():
        observed["picker_loaded_inside_scope"] = "scoped_profile" in observed
        return fake_ctx

    def _fake_build_payload(ctx, *, explicit_only=False, include_unconfigured=False, refresh=False):
        observed["ctx"] = ctx
        observed["flags"] = {
            "explicit_only": explicit_only,
            "include_unconfigured": include_unconfigured,
            "refresh": refresh,
        }
        return {
            "providers": [{"slug": "nous", "name": "Nous — Portal", "models": ["nous-hermes-3"]}],
            "model": "nous-hermes-3",
            "provider": "nous",
        }

    full_sha = "764DDF0998C092F84C5D5BA8F33D43C0AE768346"
    monkeypatch.setattr(_web_server_profiles, "_config_profile_scope", _fake_profile_scope)
    monkeypatch.setattr(_inventory, "load_picker_context", _fake_load_picker_context)
    monkeypatch.setattr(_inventory, "build_model_options_payload", _fake_build_payload)
    monkeypatch.setattr(
        _version_info,
        "get_version_info",
        lambda: SimpleNamespace(commit=full_sha),
    )

    rc = _inventory._cli_main(
        [
            "--json",
            "--profile",
            "work",
            "--explicit-only",
            "--include-unconfigured",
            "--refresh",
        ]
    )

    assert rc == 0
    assert observed["scoped_profile"] == "work"
    assert observed["picker_loaded_inside_scope"] is True
    assert observed["ctx"] == fake_ctx
    assert observed["flags"] == {
        "explicit_only": True,
        "include_unconfigured": True,
        "refresh": True,
    }

    raw_out = capsys.readouterr().out.strip()
    envelope = json.loads(raw_out)
    assert envelope["ok"] is True
    assert envelope["loaded_commit"] == full_sha
    assert envelope["loaded_short_commit"] == "764ddf0998"
    assert Path(envelope["module_file"]).resolve() == Path(_inventory.__file__).resolve()
    assert envelope["profile"] == "work"
    assert envelope["payload"]["providers"][0]["name"] == "Nous — Portal"


def test_inventory_cli_falls_back_to_current_code_sha_and_default_profile(monkeypatch, capsys):
    """When get_version_info().commit is None, _cli_main falls back to current_code_sha()."""
    fallback_sha = "d6f16caee91723f7337d1093ac4425fbf5cd5e35"

    monkeypatch.setattr(
        _web_server_profiles,
        "_config_profile_scope",
        lambda profile: contextlib.nullcontext(),
    )
    monkeypatch.setattr(
        _inventory,
        "load_picker_context",
        lambda: _inventory.ConfigContext("", "", "", {}, []),
    )
    monkeypatch.setattr(
        _inventory,
        "build_model_options_payload",
        lambda ctx, **kw: {"providers": [], "model": "", "provider": ""},
    )
    monkeypatch.setattr(
        _version_info,
        "get_version_info",
        lambda: SimpleNamespace(commit=None),
    )
    monkeypatch.setattr(_code_skew, "current_code_sha", lambda: fallback_sha)

    rc = _inventory._cli_main(["--json"])
    assert rc == 0

    envelope = json.loads(capsys.readouterr().out.strip())
    assert envelope["ok"] is True
    assert envelope["loaded_commit"] == fallback_sha
    assert envelope["loaded_short_commit"] == "d6f16caee9"
    assert envelope["profile"] == "default"
    assert envelope["payload"] == {"providers": [], "model": "", "provider": ""}


def test_inventory_cli_subprocess_main_entrypoint_runs_under_isolated_flags(tmp_path):
    """End-to-end execution of `python -B -E -m hermes_cli.inventory --json` inside the worktree."""
    isolated_home = tmp_path / "hermes_home"
    _seed_isolated_hermes_home(isolated_home)

    child_env = dict(os.environ)
    child_env.pop("HERMES_MANAGED_DIR", None)
    child_env["HERMES_HOME"] = str(isolated_home)
    child_env["HERMES_GOVERNANCE_AUDIT_DISABLE"] = "1"

    completed = subprocess.run(
        [sys.executable, "-B", "-E", "-m", "hermes_cli.inventory", "--json", "--explicit-only"],
        cwd=str(WORKTREE_ROOT),
        env=child_env,
        capture_output=True,
        timeout=10.0,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    envelope = json.loads(completed.stdout.decode("utf-8"))
    assert envelope["ok"] is True
    assert len(envelope["loaded_commit"]) == 40
    assert envelope["loaded_short_commit"] == envelope["loaded_commit"].lower()[:10]
    assert Path(envelope["module_file"]).resolve() == (WORKTREE_ROOT / "hermes_cli" / "inventory.py").resolve()
    assert envelope["profile"] == "default"
    assert isinstance(envelope["payload"].get("providers"), list)


class _FakePipe:
    """In-memory binary pipe supporting chunked reads and optional blocking on an Event."""

    def __init__(self, data: bytes = b"", *, block_until: threading.Event | None = None):
        self._buf = io.BytesIO(data)
        self._block_until = block_until
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if self._block_until is not None and not self._block_until.is_set():
            self._block_until.wait(timeout=5.0)
        if self.closed:
            return b""
        return self._buf.read(size)

    def close(self) -> None:
        self.closed = True


class _FakeProc:
    """Deterministic Popen test double driven by threading.Event (zero wall-clock sleeps)."""

    def __init__(
        self,
        *,
        stdout_bytes: bytes = b"",
        stderr_bytes: bytes = b"",
        returncode: int = 0,
        pid: int = 42424,
        hang_event: threading.Event | None = None,
    ):
        self.pid = pid
        self._returncode = returncode
        self._hang_event = hang_event
        self._killed = False
        self.stdout = _FakePipe(stdout_bytes, block_until=hang_event)
        self.stderr = _FakePipe(stderr_bytes)

    def poll(self) -> int | None:
        if self._killed:
            return -9
        if self._hang_event is not None and not self._hang_event.is_set():
            return None
        return self._returncode

    def wait(self, timeout: float | None = None) -> int:
        if self._hang_event is not None and not self._hang_event.is_set():
            finished = self._hang_event.wait(timeout=timeout)
            if not finished and not self._killed:
                raise subprocess.TimeoutExpired(cmd=["python", "-m", "hermes_cli.inventory"], timeout=timeout or 0.0)
        return -9 if self._killed else self._returncode

    def kill(self) -> None:
        self._killed = True
        if self._hang_event is not None:
            self._hang_event.set()
        self.stdout.close()
        self.stderr.close()


def test_sha_prefix_normalization_handles_40_char_10_char_git_ref_and_invalid_inputs():
    """normalize_rev_prefix canonicalizes 10..40-char git hex SHAs and rejects malformed labels."""
    norm = _web_server_config.normalize_rev_prefix
    assert norm("764DDF0998C092F84C5D5BA8F33D43C0AE768346") == "764ddf0998"
    assert norm("  764ddf0998  ") == "764ddf0998"
    assert norm("git:refs/heads/main:d6f16caee91723f7337d1093ac4425fbf5cd5e35") == "d6f16caee9"
    assert norm("git:HEAD:7ccfa2f506") == "7ccfa2f506"
    assert norm("git:refs/heads/main:unresolved") is None
    assert norm("unresolved") is None
    assert norm("abc123456") is None
    assert norm("deadbeef00_not_hex") is None
    assert norm("") is None
    assert norm(None) is None


def test_adapter_accepts_40_char_child_commit_against_10_char_disk_rev_and_builds_argv(tmp_path):
    """SubprocessInventoryAdapter matches 40-char loaded_commit against 10-char disk_rev."""
    proj_root = tmp_path / "repo"
    (proj_root / "hermes_cli").mkdir(parents=True)
    mod_file = proj_root / "hermes_cli" / "inventory.py"
    mod_file.write_text("# stub\n", encoding="utf-8")

    full_sha = "764ddf0998c092f84c5d5ba8f33d43c0ae768346"
    captured_calls: list[tuple[list[str], dict[str, object]]] = []

    def _fake_popen(argv, **kwargs):
        captured_calls.append((list(argv), dict(kwargs)))
        body = json.dumps(
            {
                "ok": True,
                "loaded_commit": full_sha.upper(),
                "loaded_short_commit": "764ddf0998",
                "module_file": str(mod_file),
                "profile": "work",
                "payload": {
                    "providers": [{"slug": "openrouter", "models": ["anthropic/claude-sonnet-4.6"]}],
                    "model": "anthropic/claude-sonnet-4.6",
                    "provider": "openrouter",
                },
            }
        ).encode("utf-8")
        return _FakeProc(stdout_bytes=body, returncode=0)

    adapter = _web_server_config.SubprocessInventoryAdapter(
        project_root=proj_root,
        code_sha_fn=lambda: full_sha,
        popen_fn=_fake_popen,
    )
    req = _web_server_config.InventoryRequest(
        disk_rev="764ddf0998",
        profile="work",
        explicit_only=True,
        include_unconfigured=True,
        refresh=False,
    )
    resp = adapter.fetch_options(req)

    assert resp.ok is True
    assert resp.loaded_short_commit == "764ddf0998"
    assert resp.profile == "work"
    assert resp.payload["provider"] == "openrouter"
    assert len(captured_calls) == 1
    argv, kwargs = captured_calls[0]
    assert argv == [
        sys.executable,
        "-B",
        "-E",
        "-m",
        "hermes_cli.inventory",
        "--json",
        "--profile",
        "work",
        "--explicit-only",
        "--include-unconfigured",
    ]
    assert kwargs["cwd"] == str(proj_root)


def test_adapter_fail_closed_on_sha_mismatch_outside_project_root_and_unstable_post_sha(tmp_path):
    """SubprocessInventoryAdapter fails closed on SHA mismatch, foreign module_file, or mid-spawn HEAD drift."""
    proj_root = tmp_path / "repo"
    (proj_root / "hermes_cli").mkdir(parents=True)
    inside_mod = proj_root / "hermes_cli" / "inventory.py"
    inside_mod.write_text("# stub\n", encoding="utf-8")
    outside_mod = tmp_path / "foreign_site_packages" / "inventory.py"
    outside_mod.parent.mkdir(parents=True)
    outside_mod.write_text("# foreign\n", encoding="utf-8")

    disk_sha = "d6f16caee91723f7337d1093ac4425fbf5cd5e35"
    other_sha = "99999999991723f7337d1093ac4425fbf5cd5e35"

    # 1. Child reports stale/mismatched loaded_commit.
    adapter_mismatch = _web_server_config.SubprocessInventoryAdapter(
        project_root=proj_root,
        code_sha_fn=lambda: disk_sha,
        popen_fn=lambda argv, **kw: _FakeProc(
            stdout_bytes=json.dumps(
                {
                    "ok": True,
                    "loaded_commit": other_sha,
                    "loaded_short_commit": other_sha[:10],
                    "module_file": str(inside_mod),
                    "profile": "default",
                    "payload": {"providers": []},
                }
            ).encode("utf-8")
        ),
    )
    with pytest.raises(_web_server_config.SubprocessInventoryError):
        adapter_mismatch.fetch_options(_web_server_config.InventoryRequest(disk_rev="d6f16caee9"))

    # 2. Child loads module_file from outside PROJECT_ROOT.
    adapter_foreign = _web_server_config.SubprocessInventoryAdapter(
        project_root=proj_root,
        code_sha_fn=lambda: disk_sha,
        popen_fn=lambda argv, **kw: _FakeProc(
            stdout_bytes=json.dumps(
                {
                    "ok": True,
                    "loaded_commit": disk_sha,
                    "loaded_short_commit": disk_sha[:10],
                    "module_file": str(outside_mod),
                    "profile": "default",
                    "payload": {"providers": []},
                }
            ).encode("utf-8")
        ),
    )
    with pytest.raises(_web_server_config.SubprocessInventoryError):
        adapter_foreign.fetch_options(_web_server_config.InventoryRequest(disk_rev="d6f16caee9"))

    # 3. current_code_sha() changes mid-spawn (pre_sha != post_sha).
    sha_reads = iter([disk_sha, other_sha])
    adapter_unstable = _web_server_config.SubprocessInventoryAdapter(
        project_root=proj_root,
        code_sha_fn=lambda: next(sha_reads),
        popen_fn=lambda argv, **kw: _FakeProc(
            stdout_bytes=json.dumps(
                {
                    "ok": True,
                    "loaded_commit": disk_sha,
                    "loaded_short_commit": disk_sha[:10],
                    "module_file": str(inside_mod),
                    "profile": "default",
                    "payload": {"providers": []},
                }
            ).encode("utf-8")
        ),
    )
    with pytest.raises(_web_server_config.SubprocessInventoryError):
        adapter_unstable.fetch_options(_web_server_config.InventoryRequest(disk_rev="d6f16caee9"))

    # 4. Non-zero exit code or malformed JSON / missing providers list.
    for bad_proc in (
        _FakeProc(stdout_bytes=b"{}", returncode=2),
        _FakeProc(stdout_bytes=b"not-json", returncode=0),
        _FakeProc(
            stdout_bytes=json.dumps(
                {
                    "ok": True,
                    "loaded_commit": disk_sha,
                    "loaded_short_commit": disk_sha[:10],
                    "module_file": str(inside_mod),
                    "profile": "default",
                    "payload": {"providers": "not-a-list"},
                }
            ).encode("utf-8"),
            returncode=0,
        ),
    ):
        adapter_bad = _web_server_config.SubprocessInventoryAdapter(
            project_root=proj_root,
            code_sha_fn=lambda: disk_sha,
            popen_fn=lambda argv, _p=bad_proc, **kw: _p,
        )
        with pytest.raises(_web_server_config.SubprocessInventoryError):
            adapter_bad.fetch_options(_web_server_config.InventoryRequest(disk_rev="d6f16caee9"))


def test_adapter_fail_closed_on_timeout_and_oversize_stdout_terminates_process_tree(tmp_path):
    """Timeouts and >1 MiB stdout responses terminate the child process tree and fail closed."""
    proj_root = tmp_path / "repo"
    (proj_root / "hermes_cli").mkdir(parents=True)
    inside_mod = proj_root / "hermes_cli" / "inventory.py"
    inside_mod.write_text("# stub\n", encoding="utf-8")
    disk_sha = "d6f16caee91723f7337d1093ac4425fbf5cd5e35"

    # 1. Timeout path kills child tree.
    hang_gate = threading.Event()
    terminated_timeout: list[int] = []
    hung_proc = _FakeProc(hang_event=hang_gate, pid=77701)

    def _record_terminate_timeout(proc):
        terminated_timeout.append(proc.pid)
        proc.kill()

    adapter_timeout = _web_server_config.SubprocessInventoryAdapter(
        project_root=proj_root,
        timeout_s=0.05,
        code_sha_fn=lambda: disk_sha,
        popen_fn=lambda argv, **kw: hung_proc,
        terminate_fn=_record_terminate_timeout,
    )
    try:
        with pytest.raises(_web_server_config.SubprocessInventoryError, match="timed out"):
            adapter_timeout.fetch_options(_web_server_config.InventoryRequest(disk_rev="d6f16caee9"))
    finally:
        hang_gate.set()
    assert terminated_timeout == [77701]

    # 2. Oversize stdout (> 1 MiB) kills child tree and leaves cache empty.
    terminated_oversize: list[int] = []
    oversize_bytes = b"{" + (b"x" * (_web_server_config.MAX_INVENTORY_STDOUT_BYTES + 4096))
    oversize_proc = _FakeProc(stdout_bytes=oversize_bytes, pid=77702)

    def _record_terminate_oversize(proc):
        terminated_oversize.append(proc.pid)
        proc.kill()

    adapter_oversize = _web_server_config.SubprocessInventoryAdapter(
        project_root=proj_root,
        code_sha_fn=lambda: disk_sha,
        popen_fn=lambda argv, **kw: oversize_proc,
        terminate_fn=_record_terminate_oversize,
    )
    with pytest.raises(_web_server_config.SubprocessInventoryError, match="stdout"):
        adapter_oversize.fetch_options(_web_server_config.InventoryRequest(disk_rev="d6f16caee9"))
    assert terminated_oversize == [77702]


def test_singleflight_coalescing_and_ttl_cache_with_refresh_bypass(tmp_path):
    """Concurrent identical requests coalesce onto one child; 60s TTL cache honors refresh=True bypass."""
    proj_root = tmp_path / "repo"
    (proj_root / "hermes_cli").mkdir(parents=True)
    inside_mod = proj_root / "hermes_cli" / "inventory.py"
    inside_mod.write_text("# stub\n", encoding="utf-8")
    disk_sha = "d6f16caee91723f7337d1093ac4425fbf5cd5e35"

    spawn_started = threading.Event()
    allow_finish = threading.Event()
    spawn_argvs: list[list[str]] = []
    now = [100.0]

    def _gated_popen(argv, **kwargs):
        spawn_argvs.append(list(argv))
        call_no = len(spawn_argvs)
        spawn_started.set()
        if call_no == 1:
            allow_finish.wait(timeout=5.0)
        body = json.dumps(
            {
                "ok": True,
                "loaded_commit": disk_sha,
                "loaded_short_commit": disk_sha[:10],
                "module_file": str(inside_mod),
                "profile": "default",
                "payload": {"providers": [{"slug": f"call-{call_no}", "models": []}], "model": "", "provider": ""},
            }
        ).encode("utf-8")
        return _FakeProc(stdout_bytes=body, returncode=0)

    adapter = _web_server_config.SubprocessInventoryAdapter(
        project_root=proj_root,
        cache_ttl_s=60.0,
        clock=lambda: now[0],
        code_sha_fn=lambda: disk_sha,
        popen_fn=_gated_popen,
    )

    req_default = _web_server_config.InventoryRequest(disk_rev="d6f16caee9", profile=None, explicit_only=True)
    req_current_alias = _web_server_config.InventoryRequest(
        disk_rev="d6f16caee9", profile="current", explicit_only=True
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(adapter.fetch_options, req_default if i % 2 == 0 else req_current_alias) for i in range(4)]
        assert spawn_started.wait(timeout=5.0)
        allow_finish.set()
        results = [f.result(timeout=5.0) for f in futs]

    assert len(spawn_argvs) == 1
    assert all(r.payload["providers"][0]["slug"] == "call-1" for r in results)

    # Within 60s TTL: cache hit (0 additional spawns).
    now[0] = 159.5
    cached_resp = adapter.fetch_options(req_default)
    assert cached_resp.payload["providers"][0]["slug"] == "call-1"
    assert len(spawn_argvs) == 1

    # refresh=True bypasses cache and passes --refresh.
    now[0] = 130.0
    refreshed_resp = adapter.fetch_options(
        _web_server_config.InventoryRequest(disk_rev="d6f16caee9", profile=None, explicit_only=True, refresh=True)
    )
    assert len(spawn_argvs) == 2
    assert "--refresh" in spawn_argvs[1]
    assert refreshed_resp.payload["providers"][0]["slug"] == "call-2"

    # Past 60s TTL from refresh timestamp (130.0 + 60.1 = 190.1): cache expires and spawns fresh child.
    now[0] = 190.1
    expired_resp = adapter.fetch_options(req_default)
    assert len(spawn_argvs) == 3
    assert expired_resp.payload["providers"][0]["slug"] == "call-3"


def test_route_get_model_options_uses_fake_adapter_on_skew_and_fail_closed_503(monkeypatch):
    """GET /api/model/options delegates to InventoryAdapterProtocol during skew and fails closed with 503."""
    monkeypatch.setattr(_code_skew, "detect_code_skew", lambda: ("7ccfa2f506", "d6f16caee9"))

    in_process_calls: list[int] = []
    monkeypatch.setattr(
        "hermes_cli.inventory.build_model_options_payload",
        lambda *a, **k: in_process_calls.append(1) or {"providers": []},
    )

    expected_payload = {
        "providers": [{"slug": "nous", "models": ["nous-hermes-3"]}],
        "model": "nous-hermes-3",
        "provider": "nous",
    }
    fake_ok = _web_server_config.FakeInventorySubprocessAdapter(
        loaded_commit="d6f16caee91723f7337d1093ac4425fbf5cd5e35",
        payload=expected_payload,
    )
    monkeypatch.setattr(_web_server_config, "_inventory_adapter", fake_ok)

    result = asyncio.run(
        _rt_models.get_model_options(profile="work", refresh=True, include_unconfigured=False, explicit_only=True)
    )
    assert result == expected_payload
    assert in_process_calls == []
    assert fake_ok.requests == [
        _web_server_config.InventoryRequest(
            disk_rev="d6f16caee9",
            profile="work",
            explicit_only=True,
            include_unconfigured=False,
            refresh=True,
        )
    ]

    # Mismatched SHA in FakeInventorySubprocessAdapter -> HTTP 503 Restart required.
    fake_mismatch = _web_server_config.FakeInventorySubprocessAdapter(
        loaded_commit="7ccfa2f506000000000000000000000000000000",
        payload=expected_payload,
    )
    monkeypatch.setattr(_web_server_config, "_inventory_adapter", fake_mismatch)
    with pytest.raises(HTTPException) as exc_mismatch:
        asyncio.run(_rt_models.get_model_options())
    assert exc_mismatch.value.status_code == 503
    assert "restart required" in str(exc_mismatch.value.detail).lower()
    assert in_process_calls == []


def test_route_end_to_end_real_subprocess_adapter_serves_options_during_skew(monkeypatch, tmp_path):
    """End-to-end GET /api/model/options during skew spawns real inventory CLI and passes SHA attestation."""
    isolated_home = tmp_path / "hermes_home"
    _seed_isolated_hermes_home(isolated_home)
    monkeypatch.delenv("HERMES_MANAGED_DIR", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(isolated_home))
    monkeypatch.setenv("HERMES_GOVERNANCE_AUDIT_DISABLE", "1")

    live_disk_sha = _code_skew.current_code_sha()
    assert live_disk_sha and len(live_disk_sha) == 40
    monkeypatch.setattr(
        _code_skew,
        "_boot_fingerprint",
        "git:refs/heads/main:7ccfa2f506000000000000000000000000000000",
    )
    assert _code_skew.detect_code_skew() == ("7ccfa2f506", live_disk_sha[:10])

    real_adapter = _web_server_config.SubprocessInventoryAdapter(project_root=WORKTREE_ROOT)
    monkeypatch.setattr(_web_server_config, "_inventory_adapter", real_adapter)

    result = asyncio.run(_rt_models.get_model_options(explicit_only=True))
    assert isinstance(result.get("providers"), list)
    assert result.get("provider") == "openrouter"


def test_model_set_503_remains_fail_closed_during_code_skew(monkeypatch):
    """POST /api/model/set stays HTTP 503 fail-closed even when GET /api/model/options succeeds via adapter."""
    monkeypatch.setattr(_code_skew, "detect_code_skew", lambda: ("7ccfa2f506", "d6f16caee9"))
    fake_ok = _web_server_config.FakeInventorySubprocessAdapter(
        loaded_commit="d6f16caee91723f7337d1093ac4425fbf5cd5e35",
        payload={"providers": [], "model": "", "provider": ""},
    )
    monkeypatch.setattr(_web_server_config, "_inventory_adapter", fake_ok)

    applied: list[int] = []
    monkeypatch.setattr(_rt_models, "_apply_model_assignment_sync", lambda *a, **k: applied.append(1))

    body = _rt_models.ModelAssignment(scope="main", provider="nous", model="nous-hermes-3")
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(_rt_models.set_model_assignment(body))

    assert excinfo.value.status_code == 503
    assert "restart required" in str(excinfo.value.detail).lower()
    assert applied == []


def test_adapter_terminate_process_tree_invokes_taskkill_and_skips_exited_proc(monkeypatch):
    """_terminate_process_tree kills live child trees and is a no-op once proc.poll() is not None."""
    run_calls: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        run_calls.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", _fake_run)

    exited_proc = _FakeProc(returncode=0, pid=91001)
    _web_server_config._terminate_process_tree(exited_proc)
    assert run_calls == []

    hang_gate = threading.Event()
    live_proc = _FakeProc(hang_event=hang_gate, pid=91002)
    try:
        _web_server_config._terminate_process_tree(live_proc)
    finally:
        hang_gate.set()

    if sys.platform == "win32":
        assert len(run_calls) == 1
        assert "taskkill" in run_calls[0][0].lower()
        assert "91002" in run_calls[0]
    assert live_proc.poll() is not None
