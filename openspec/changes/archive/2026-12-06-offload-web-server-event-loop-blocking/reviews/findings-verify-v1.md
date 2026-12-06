# Stage 3 Implementation Verification Review (v1): `offload-web-server-event-loop-blocking`

Verdict: APPROVED

- **Worktree**: `O:/workspaces/.worktrees/wt-offload-web-server-event-loop-blocking` (base `260807a6e2`, branch `feat/offload-web-server-event-loop-blocking`, commit `b58082280b9dd98a5f8b0814cf98c868313f1b82`)
- **OpenSpec Change**: `O:/workspaces/oss/hermes-agent/openspec/changes/offload-web-server-event-loop-blocking/` (`10/10 [x]` tasks; `openspec validate --strict` valid)
- **Primary Checkout §9 Isolation**: `git -C O:/workspaces/oss/hermes-agent status --short` shows only `?? openspec/changes/offload-web-server-event-loop-blocking/` (0 source edits).
- **Changed Files**: 21 files (17 production + 4 new test files, `+2580/-253`).

---

## Independent Proof Execution

Ran in `O:/workspaces/.worktrees/wt-offload-web-server-event-loop-blocking` with `HERMES_GOVERNANCE_AUDIT_DISABLE=1`, isolated temp `HERMES_HOME`/`TEMP`/`TMP`, and `HERMES_MANAGED_DIR`/`TMPDIR`/`HERMES_SCRATCH_DIR` unset:

1. **13-Suite Pytest Proof** (with `-k "not test_native_http_refresh_ws_ticket_and_logout_after_id_token_expiry"` per `#24` pre-existing `refresh_reuse_detection` upstream regression):
   - Command: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider tests/plugins/dashboard_auth/test_oidc_session_read_path.py tests/plugins/dashboard_auth/test_oidc_application_sessions.py tests/plugins/dashboard_auth/test_dashboard_auth_host_ownership.py tests/hermes_cli/test_dashboard_auth_verify_offloop.py tests/hermes_cli/test_dashboard_auth_middleware.py tests/hermes_cli/test_dashboard_auth_ws_auth.py tests/hermes_cli/test_dashboard_auth_session_token_gate.py tests/hermes_cli/test_web_server_profile_scope_offloop.py tests/hermes_cli/test_web_server_plugin_consent_offloop.py tests/hermes_cli/test_web_server_plugin_secret_scope.py tests/hermes_cli/test_web_server_config_offloop.py tests/hermes_cli/test_web_server_executor_isolation.py tests/hermes_cli/test_web_server_launch_env_freeze.py -k "not test_native_http_refresh_ws_ticket_and_logout_after_id_token_expiry"`
   - Output: `152 passed, 1 deselected, 1 warning in 21.69s` (exit `0`).
2. **Ruff Check** (all 21 modified files):
   - Command: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m ruff check --config ruff.toml <21 changed files>`
   - Output: `All checks passed!` (exit `0`).
3. **Code Health Ratchet**:
   - Command: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E scripts/check --only health` and `python -m scripts.code_health --base 260807a6e2 --head HEAD`
   - Output: `code health: 21 files vs 260807a6e2d4: 0 blocking, 0 advisory` (exit `0`). All 7 `# health: allow` waivers audited (`HX016` on `async_config_profile_scope`, 6 `HX013` heartbeat/stub sleeps in off-loop tests). *(Note: `scripts/check --commit HEAD` fails on Windows checkout-index MAX_PATH in `website/i18n/zh-Hans/...`, unrelated to this diff.)*
4. **OS Marker Fakes / Diff Hygiene / OpenSpec Validate**:
   - `scripts/ci/check_os_marker_fakes.py` -> `All checks passed!` (exit `0`).
   - `git diff --check 260807a6e2` -> exit `0`.
   - `openspec.cmd validate offload-web-server-event-loop-blocking --strict --json` -> `valid=true, issues=[], passed=1, failed=0` (exit `0`).

---

## Axis 1: Standards, Concurrency, Security & Code Health

**PASS (0 blocking findings; 1 non-blocking nit)**.

- **Thread Safety & Zero-TTL Singleflight (`hermes_cli/dashboard_auth/middleware.py`)**: `_VERIFY_FLIGHTS` uses `WeakKeyDictionary[loop, dict[key, (provider, task)]]` keyed by `(id(provider), sha256(token).digest())`, retains `provider` ref in flight to prevent `id()` reuse, never caches raw tokens or post-completion outcomes (`pending.pop(key, None)` in `finally:`), isolates waiter cancellation via `asyncio.shield(task)`, and attaches a done-callback exception consumer.
- **Two-Phase ContextVar LIFO & Fail-Closed Guarantees (`hermes_cli/web_server_profiles.py`)**: Phase 1 resolves paths via `hermes_home_key` and hydrates/builds secrets off-loop on AnyIO `run_in_threadpool` (`no-stale-overwrite` check against `gen_before + own_ss_delta`); Phase 2 binds `_hermes_home_scope`, `_remember_web_prepared` (task-weakref isolated), and `set_secret_scope(dict(prepared.secrets), ...)` in LIFO order on the entering task; secondary profiles always call `activate_multi_profile_hosting()` and `multiplex_active` partitions `_PROFILE_SCOPE_CACHE`.
- **Executor Isolation**: All offloaded auth, profile scope, and plugin consent calls use Starlette/AnyIO `run_in_threadpool`, proven independent of `asyncio`'s default executor.
- **HX002 & Line Caps**: Zero new `HERMES_*` env vars introduced; TTLs use internal constants (`_PROFILE_SCOPE_CACHE_TTL_S`, `_PLUGIN_CONSENT_CACHE_TTL_S`, `_UNDER_PYTEST = 0.0`).
- **Non-blocking nit**: `hermes_cli/web_server_profiles.py` has a trivial 1-line forwarding wrapper `_effective_profile_scope_scope_ttl()` -> `_effective_profile_scope_cache_ttl_s()`.

---

## Axis 2: Spec Fidelity (Tasks 1.1–5.1 & Delta Specs)

**PASS (0 findings)**.

- **Cluster A (`specs/dashboard-auth/spec.md`, Tasks 2.1–2.3)**:
  - `OIDCSessionStore._read_connection()` (`plugins/dashboard_auth/self_hosted/sessions.py`) skips `mkdir`/`touch`/DDL on steady-state reads, caches `_tracking_path` per store path, returns `None` on missing/empty (`"no such table"`) DB, and raises `ProviderError` on lock/corruption/I/O.
  - `verify_access_token_async` (`middleware.py`) and `scan_session_providers_async` (`request_utils.py`) wired into `_serve_bearer` and `gated_auth_middleware` (`query_token` + cookie `at`).
  - `_ws_auth_reason_async` + `_ws_auth_ok_async` (`web_server_chat.py`) wired into `async def _ws_gate` (`/api/console`, `/api/pty`, `/api/host-terminal`), `chat_ws.py`, `audio.py`, and `web_server_plugin_profiles.py`.
- **Cluster B (`specs/web-server-event-loop-offload/spec.md`, Tasks 3.1–3.3)**:
  - `secret_source_generation()` (`env_loader.py`) and `managed_cache_generation()` (`managed_scope.py`) implemented and wired with `env_file_generation()`, `config_write_generation()`, and `invalidate_profile_scope_cache`.
  - All async middleware/WS gates and async routers (`web_server.py`, `web_server_dashboard.py` incl. `_async_native_ws_scope`, `web_server_plugin_profiles.py`, `web_routers/{status,actions,audio,cron,files,messaging}.py`) migrated to `async_config_profile_scope` / `async_plugin_request_scope`; sync thread callers (`web_routers/oauth.py:433`, `web_server_oauth.py:545`) retained on `_config_profile_scope`.
- **Cluster C (`specs/web-server-event-loop-offload/spec.md`, Tasks 4.1–4.2)**:
  - `_plugin_api_request_refused`, `in_process_router_refused`, `forward_secondary_plugin_request`, and `refuse_secondary_plugin_socket` offloaded via `run_in_threadpool`; `_PLUGIN_ENABLE_SETS_CACHE` fails closed on unreadable config without caching errors.
  - `is_startup_ready()` (`web_server.py`) switched from `load_config()` to `load_config_readonly()` while preserving HTTP `503` + `Retry-After: 3`.
- **Permanent AST Guard (Task 5.1)**: `test_no_blocking_calls_in_async_web_handlers` in `tests/hermes_cli/test_web_server_profile_scope_offloop.py` enforces zero direct sync calls across 50+ `web_server*`, `web_routers/*`, and `dashboard_auth/*` modules.
