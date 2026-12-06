"""Regression tests for two-phase async profile & secret scope resolution (ISS-06 Cluster B)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import threading
import time

from fastapi import HTTPException
import pytest

from agent.secret_scope import (
    current_secret_scope,
    get_secret,
    invalidate_env_file_cache,
    is_multiplex_active,
    set_multiplex_active,
)
from hermes_cli import config_backend, env_loader, managed_scope, profiles as profiles_mod
import hermes_cli.web_server_plugin_profiles as plugin_profiles_mod
import hermes_cli.web_server_profiles as web_profiles_mod
from hermes_constants import get_hermes_home, get_hermes_home_override, reset_hermes_home_key_cache
import tui_gateway.launch_profile_policy as lpp


@pytest.fixture
def multi_profile_sandbox(monkeypatch, _isolate_hermes_home):
    reset_hermes_home_key_cache()
    default_home = get_hermes_home()
    profiles_root = default_home / "profiles"
    profiles_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: profiles_root)

    (default_home / ".env").write_text("SHARED_KEY=from-default-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("LAUNCH_ENV_ONLY_KEY", "launch-secret-only")

    worker_home = profiles_root / "workerb"
    worker_home.mkdir(parents=True, exist_ok=True)
    (worker_home / ".env").write_text("PROBE_KEY=sk-workerb\nSHARED_KEY=from-workerb\n", encoding="utf-8")
    (worker_home / "config.yaml").write_text("model:\n  default: test-model\n", encoding="utf-8")

    prev_multiplex = is_multiplex_active()
    monkeypatch.setattr(lpp, "_snapshot", None)
    set_multiplex_active(False)
    if hasattr(web_profiles_mod, "invalidate_profile_scope_cache"):
        web_profiles_mod.invalidate_profile_scope_cache()
    try:
        yield default_home, profiles_root, worker_home
    finally:
        set_multiplex_active(prev_multiplex)
        reset_hermes_home_key_cache()
        if hasattr(web_profiles_mod, "invalidate_profile_scope_cache"):
            web_profiles_mod.invalidate_profile_scope_cache()


def test_async_config_profile_scope_and_plugin_request_scope_keep_event_loop_responsive(
    multi_profile_sandbox, monkeypatch
):
    assert hasattr(web_profiles_mod, "async_config_profile_scope"), "async_config_profile_scope missing"
    assert hasattr(plugin_profiles_mod, "async_plugin_request_scope"), "async_plugin_request_scope missing"
    default_home, _profiles_root, worker_home = multi_profile_sandbox

    entered = threading.Event()
    release = threading.Event()
    real_hydrate = env_loader.hydrate_profile_secret_sources

    def slow_hydrate(home):
        entered.set()
        release.wait(0.5)
        return real_hydrate(home)

    monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources", slow_hydrate)

    async def _scenario() -> None:
        ticks = 0
        stop = asyncio.Event()

        async def _heartbeat() -> None:
            nonlocal ticks
            while not stop.is_set():
                # health: allow HX013 -- heartbeat interval proving event loop advances during 0.5s sync hydration
                await asyncio.sleep(0.01)
                if entered.is_set():
                    ticks += 1
                    if ticks >= 8:
                        release.set()

        hb = asyncio.create_task(_heartbeat())
        await asyncio.sleep(0)
        try:
            async with web_profiles_mod.async_config_profile_scope("workerb") as scoped:
                assert scoped == worker_home
                assert get_hermes_home() == worker_home
                assert get_secret("PROBE_KEY") == "sk-workerb"
                assert get_secret("LAUNCH_ENV_ONLY_KEY") is None
                assert is_multiplex_active() is True
        finally:
            release.set()
            stop.set()
            await hb

        assert ticks >= 5, f"async_config_profile_scope stalled event loop (ticks={ticks})"
        assert get_hermes_home() == default_home
        assert current_secret_scope() is None

        # Also verify launch_secret_scope blocking is offloaded via async_plugin_request_scope / current profile.
        entered.clear()
        release.clear()
        real_launch = lpp.launch_secret_scope

        def slow_launch(home, **kwargs):
            entered.set()
            release.wait(0.5)
            return real_launch(home, **kwargs)

        monkeypatch.setattr(lpp, "launch_secret_scope", slow_launch)
        ticks_launch = 0
        stop_launch = asyncio.Event()

        async def _hb_launch() -> None:
            nonlocal ticks_launch
            while not stop_launch.is_set():
                # health: allow HX013 -- heartbeat interval proving launch scope preparation runs off-loop
                await asyncio.sleep(0.01)
                if entered.is_set():
                    ticks_launch += 1
                    if ticks_launch >= 8:
                        release.set()

        hb2 = asyncio.create_task(_hb_launch())
        await asyncio.sleep(0)
        try:
            async with web_profiles_mod.async_config_profile_scope(None) as scoped_default:
                assert scoped_default is None
                assert get_hermes_home() == default_home
                assert get_secret("LAUNCH_ENV_ONLY_KEY") == "launch-secret-only"
        finally:
            release.set()
            stop_launch.set()
            await hb2
        assert ticks_launch >= 5, f"Launch profile scope stalled event loop (ticks={ticks_launch})"

        # Verify async_plugin_request_scope binds ?profile=workerb off-loop cleanly.
        scope = {"type": "http", "query_string": b"profile=workerb"}
        async with plugin_profiles_mod.async_plugin_request_scope(scope):
            assert get_hermes_home() == worker_home
            assert get_secret("PROBE_KEY") == "sk-workerb"
        assert get_hermes_home() == default_home
        assert current_secret_scope() is None

    asyncio.run(_scenario())


def test_contextvar_propagation_to_awaits_and_worker_threads_and_lifo_reset(multi_profile_sandbox):
    assert hasattr(web_profiles_mod, "async_config_profile_scope"), "async_config_profile_scope missing"
    default_home, _profiles_root, worker_home = multi_profile_sandbox

    async def _read_async() -> tuple[Path, str | None]:
        await asyncio.sleep(0)
        return get_hermes_home(), get_secret("PROBE_KEY")

    def _read_in_worker() -> tuple[Path, str | None]:
        return get_hermes_home(), get_secret("PROBE_KEY")

    async def _scenario() -> None:
        # 1. Normal exit + nested LIFO restore
        async with web_profiles_mod.async_config_profile_scope(None):
            assert get_hermes_home() == default_home
            assert get_secret("SHARED_KEY") == "from-default-dotenv"

            async with web_profiles_mod.async_config_profile_scope("workerb"):
                assert await _read_async() == (worker_home, "sk-workerb")
                assert await asyncio.to_thread(_read_in_worker) == (worker_home, "sk-workerb")

            # Restored to outer default scope (LIFO), not cleared to None prematurely!
            assert get_hermes_home() == default_home
            assert get_secret("SHARED_KEY") == "from-default-dotenv"
            assert get_secret("PROBE_KEY") is None

        assert get_hermes_home_override() is None
        assert current_secret_scope() is None

        # 2. Exception exit resets ContextVars cleanly
        with pytest.raises(RuntimeError, match="boom"):
            async with web_profiles_mod.async_config_profile_scope("workerb"):
                assert get_hermes_home() == worker_home
                raise RuntimeError("boom")
        assert get_hermes_home_override() is None
        assert current_secret_scope() is None

        # 3. asyncio.CancelledError exit resets ContextVars cleanly
        entered_body = asyncio.Event()
        never_done = asyncio.Event()

        async def _cancellable() -> None:
            async with web_profiles_mod.async_config_profile_scope("workerb"):
                assert get_hermes_home() == worker_home
                entered_body.set()
                await never_done.wait()

        task = asyncio.create_task(_cancellable())
        await entered_body.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert get_hermes_home_override() is None
        assert current_secret_scope() is None

    asyncio.run(_scenario())


def test_task_local_prepared_scope_reused_across_nested_entries_and_isolated_from_spawned_tasks(
    multi_profile_sandbox, monkeypatch
):
    assert hasattr(web_profiles_mod, "async_config_profile_scope"), "async_config_profile_scope missing"
    assert hasattr(plugin_profiles_mod, "async_plugin_request_scope"), "async_plugin_request_scope missing"
    _default_home, _profiles_root, _worker_home = multi_profile_sandbox

    import agent.secret_scope as secret_scope_mod

    build_calls = 0
    real_build = secret_scope_mod.build_profile_secret_scope

    def counting_build(home, *args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return real_build(home, *args, **kwargs)

    monkeypatch.setattr(secret_scope_mod, "build_profile_secret_scope", counting_build)

    async def _scenario() -> None:
        scope = {"type": "http", "query_string": b"profile=workerb"}
        async with plugin_profiles_mod.async_plugin_request_scope(scope):
            assert build_calls == 1
            outer_mapping = current_secret_scope()
            assert isinstance(outer_mapping, dict)

            # Nested async re-entry (simulating _plugin_route_secret_scope after _plugin_api_runtime_gate)
            async with web_profiles_mod.async_config_profile_scope("workerb"):
                assert build_calls == 1, "Nested async_config_profile_scope must reuse task-local prepared scope"
                inner_mapping = current_secret_scope()
                assert inner_mapping is not outer_mapping, "Nested entry must bind an isolated shallow copy"
                assert get_secret("PROBE_KEY") == "sk-workerb"

            # Nested synchronous re-entry on the same event-loop task
            with web_profiles_mod._config_profile_scope("workerb"):
                assert build_calls == 1, "Nested sync _config_profile_scope on same task must reuse prepared scope"
                assert get_secret("PROBE_KEY") == "sk-workerb"

            # Independently spawned background task must NOT reuse parent's task-local record!
            async def _child_task() -> str | None:
                async with web_profiles_mod.async_config_profile_scope("workerb"):
                    return get_secret("PROBE_KEY")

            child_val = await asyncio.create_task(_child_task())
            assert child_val == "sk-workerb"
            assert build_calls == 2, "Spawned child task must miss parent's weakref-bound prepared record"

    asyncio.run(_scenario())


def test_concurrent_profile_burst_coalesces_to_one_build_with_isolated_dict_copies(
    multi_profile_sandbox, monkeypatch
):
    assert hasattr(web_profiles_mod, "async_config_profile_scope"), "async_config_profile_scope missing"
    _default_home, _profiles_root, _worker_home = multi_profile_sandbox

    import agent.secret_scope as secret_scope_mod

    entered = threading.Event()
    release = threading.Event()
    build_calls = 0
    real_build = secret_scope_mod.build_profile_secret_scope

    def blocking_build(home, *args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        entered.set()
        release.wait(2.0)
        return real_build(home, *args, **kwargs)

    monkeypatch.setattr(secret_scope_mod, "build_profile_secret_scope", blocking_build)

    async def _caller(idx: int) -> tuple[str | None, str | None]:
        async with web_profiles_mod.async_config_profile_scope("workerb"):
            scope_dict = current_secret_scope()
            assert isinstance(scope_dict, dict)
            if idx == 0:
                scope_dict["POISON_KEY"] = "mutated-by-caller-0"
            await asyncio.sleep(0)
            return get_secret("PROBE_KEY"), scope_dict.get("POISON_KEY") if idx != 0 else None

    async def _scenario() -> None:
        tasks = [asyncio.create_task(_caller(i)) for i in range(10)]
        deadline = time.monotonic() + 3.0
        while not entered.is_set() and time.monotonic() < deadline:
            # health: allow HX013 -- bounded poll waiting for singleflight worker entry
            await asyncio.sleep(0.005)
        for _ in range(5):
            await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*tasks)
        assert build_calls == 1, f"Expected 10 concurrent misses to coalesce into 1 build, got {build_calls}"
        assert results == [("sk-workerb", None)] * 10

    asyncio.run(_scenario())


def test_generation_invalidations_and_mid_flight_no_stale_overwrite(
    multi_profile_sandbox, monkeypatch
):
    assert hasattr(web_profiles_mod, "async_config_profile_scope"), "async_config_profile_scope missing"
    assert hasattr(env_loader, "secret_source_generation"), "secret_source_generation missing"
    assert hasattr(managed_scope, "managed_cache_generation"), "managed_cache_generation missing"
    assert hasattr(web_profiles_mod, "invalidate_profile_scope_cache"), "invalidate_profile_scope_cache missing"
    _default_home, _profiles_root, worker_home = multi_profile_sandbox

    monkeypatch.setattr(web_profiles_mod, "_PROFILE_SCOPE_CACHE_TTL_UNDER_PYTEST", 2.0)

    import agent.secret_scope as secret_scope_mod

    build_calls = 0
    real_build = secret_scope_mod.build_profile_secret_scope

    def counting_build(home, *args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return real_build(home, *args, **kwargs)

    monkeypatch.setattr(secret_scope_mod, "build_profile_secret_scope", counting_build)

    async def _enter_workerb() -> str | None:
        async with web_profiles_mod.async_config_profile_scope("workerb"):
            return get_secret("PROBE_KEY")

    async def _scenario() -> None:
        # Initial cold build -> cached for 2.0s
        assert await _enter_workerb() == "sk-workerb"
        assert build_calls == 1
        assert await _enter_workerb() == "sk-workerb"
        assert build_calls == 1, "Expected TTL cache hit before generation bump"

        # 1. env_file_generation bump
        (worker_home / ".env").write_text("PROBE_KEY=sk-after-env\n", encoding="utf-8")
        invalidate_env_file_cache(worker_home / ".env")
        assert await _enter_workerb() == "sk-after-env"
        assert build_calls == 2

        # 2. config_write_generation bump via real config_backend writer seam
        gen_before_cfg = config_backend.config_write_generation()
        config_backend.write_changes(
            worker_home / "config.yaml",
            config_backend.Changes(set={"model.default": "updated-model"}),
        )
        assert config_backend.config_write_generation() > gen_before_cfg
        assert await _enter_workerb() == "sk-after-env"
        assert build_calls == 3

        # 3. secret_source_generation bump
        gen_before_ss = env_loader.secret_source_generation()
        env_loader.reset_secret_source_cache(worker_home)
        assert env_loader.secret_source_generation() > gen_before_ss
        assert await _enter_workerb() == "sk-after-env"
        assert build_calls == 4

        # 4. managed_cache_generation bump
        gen_before_mg = managed_scope.managed_cache_generation()
        managed_scope.invalidate_managed_cache()
        assert managed_scope.managed_cache_generation() > gen_before_mg
        assert await _enter_workerb() == "sk-after-env"
        assert build_calls == 5

        # 5. Manual invalidate_profile_scope_cache
        web_profiles_mod.invalidate_profile_scope_cache()
        assert await _enter_workerb() == "sk-after-env"
        assert build_calls == 6

        # 6. multiplex_active transition isolates pre-multiplex default scope cache
        set_multiplex_active(False)
        web_profiles_mod.invalidate_profile_scope_cache()
        launch_builds = 0
        real_launch = lpp.launch_secret_scope

        def counting_launch(home, **kwargs):
            nonlocal launch_builds
            launch_builds += 1
            return real_launch(home, **kwargs)

        monkeypatch.setattr(lpp, "launch_secret_scope", counting_launch)
        async with web_profiles_mod.async_config_profile_scope(None):
            pass
        assert launch_builds == 1
        async with web_profiles_mod.async_config_profile_scope(None):
            pass
        assert launch_builds == 1
        lpp.activate_multi_profile_hosting()
        async with web_profiles_mod.async_config_profile_scope(None):
            pass
        assert launch_builds == 2, "multiplex_active flip must partition cached launch scope"

        # 7. Mid-flight generation bump -> no-stale-overwrite!
        web_profiles_mod.invalidate_profile_scope_cache()
        calls_before_midflight = build_calls
        mid_entered = threading.Event()
        mid_release = threading.Event()

        def midflight_build(home, *args, **kwargs):
            nonlocal build_calls
            build_calls += 1
            if build_calls == calls_before_midflight + 1:
                mid_entered.set()
                mid_release.wait(2.0)
                return {"PROBE_KEY": "sk-stale-midflight"}
            return real_build(home, *args, **kwargs)

        monkeypatch.setattr(secret_scope_mod, "build_profile_secret_scope", midflight_build)
        inflight = asyncio.create_task(_enter_workerb())
        deadline = time.monotonic() + 3.0
        while not mid_entered.is_set() and time.monotonic() < deadline:
            # health: allow HX013 -- bounded poll waiting for mid-flight worker entry
            await asyncio.sleep(0.005)
        assert mid_entered.is_set(), "Mid-flight build was never entered"
        # Mutate .env + bump generation WHILE mid-flight worker is blocked!
        (worker_home / ".env").write_text("PROBE_KEY=sk-fresh-gen\n", encoding="utf-8")
        invalidate_env_file_cache(worker_home / ".env")
        mid_release.set()
        assert await inflight == "sk-stale-midflight"

        # Next call MUST NOT hit a stale cached snapshot from the mid-flight worker!
        assert await _enter_workerb() == "sk-fresh-gen"
        assert build_calls == calls_before_midflight + 2, (
            "Mid-flight generation bump must suppress stale cache publication"
        )
        # Subsequent call under the settled generation hits the fresh cache.
        assert await _enter_workerb() == "sk-fresh-gen"
        assert build_calls == calls_before_midflight + 2

    asyncio.run(_scenario())


def test_unknown_and_invalid_profiles_raise_404_400_without_caching(
    multi_profile_sandbox, monkeypatch
):
    assert hasattr(web_profiles_mod, "async_config_profile_scope"), "async_config_profile_scope missing"
    _default_home, profiles_root, _worker_home = multi_profile_sandbox
    monkeypatch.setattr(web_profiles_mod, "_PROFILE_SCOPE_CACHE_TTL_UNDER_PYTEST", 2.0)

    async def _scenario() -> None:
        with pytest.raises(HTTPException) as bad_exc:
            async with web_profiles_mod.async_config_profile_scope("../invalid"):
                pass
        assert bad_exc.value.status_code == 400
        assert get_hermes_home_override() is None
        assert current_secret_scope() is None

        with pytest.raises(HTTPException) as missing_exc:
            async with web_profiles_mod.async_config_profile_scope("freshprof"):
                pass
        assert missing_exc.value.status_code == 404
        assert get_hermes_home_override() is None
        assert current_secret_scope() is None

        # Creating freshprof right after the 404 must immediately succeed (404 was never cached).
        fresh_dir = profiles_root / "freshprof"
        fresh_dir.mkdir(parents=True, exist_ok=True)
        (fresh_dir / ".env").write_text("PROBE_KEY=sk-freshprof\n", encoding="utf-8")
        async with web_profiles_mod.async_config_profile_scope("freshprof") as scoped:
            assert scoped == fresh_dir
            assert get_secret("PROBE_KEY") == "sk-freshprof"

    asyncio.run(_scenario())


def test_no_blocking_calls_in_async_web_handlers() -> None:
    """Permanent AST guard: no migrated async def body across web_server*, web_routers/*,
    or dashboard_auth/* may directly invoke synchronous blocking auth/scope/consent helpers."""
    import ast

    forbidden_calls = frozenset({
        "_verify_access_token",
        "_ws_auth_reason",
        "_ws_auth_ok",
        "_config_profile_scope",
        "plugin_request_scope",
        "_secondary_hosted_plugin",
        "_plugin_consent_withheld",
        "_native_ws_scope",
    })

    def _callee_name(func: ast.AST) -> str | None:
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            return func.attr
        return None

    def _scan_tree(tree: ast.AST, label: str) -> list[str]:
        violations: list[str] = []

        def _walk_async_stmts(stmts: list[ast.stmt], fn_name: str) -> None:
            def _visit(node: ast.AST) -> None:
                if isinstance(node, (ast.FunctionDef, ast.Lambda, ast.ClassDef)):
                    return
                if isinstance(node, ast.Call):
                    callee = _callee_name(node.func)
                    if callee in forbidden_calls:
                        violations.append(f"{label}:{node.lineno} async def {fn_name} -> {callee}()")
                for child in ast.iter_child_nodes(node):
                    _visit(child)

            for stmt in stmts:
                _visit(stmt)

        for item in ast.walk(tree):
            if isinstance(item, ast.AsyncFunctionDef):
                _walk_async_stmts(item.body, item.name)
        return violations

    # Self-verify walker catches direct calls inside async def while skipping nested sync worker defs.
    sample = ast.parse(
        "async def bad(req):\n"
        "    with _config_profile_scope('p'):\n"
        "        return _verify_access_token(req)\n"
        "async def good(req):\n"
        "    def _worker():\n"
        "        return _verify_access_token(req)\n"
        "    return _worker\n"
    )
    sample_hits = _scan_tree(sample, "sample.py")
    assert len(sample_hits) == 2

    repo_root = Path(web_profiles_mod.__file__).resolve().parent.parent
    cli_dir = repo_root / "hermes_cli"
    targets = sorted(
        set(cli_dir.glob("web_server*.py"))
        | set((cli_dir / "web_routers").glob("*.py"))
        | set((cli_dir / "dashboard_auth").glob("*.py"))
    )
    assert len(targets) >= 50, f"Expected >=50 web/auth modules, found {len(targets)}"

    all_violations: list[str] = []
    for module_path in targets:
        rel = module_path.relative_to(repo_root).as_posix()
        parsed = ast.parse(module_path.read_text(encoding="utf-8"), filename=rel)
        all_violations.extend(_scan_tree(parsed, rel))

    assert all_violations == [], (
        "Direct synchronous blocking calls found in async def request-path handlers:\n"
        + "\n".join(f"  - {v}" for v in all_violations)
    )
