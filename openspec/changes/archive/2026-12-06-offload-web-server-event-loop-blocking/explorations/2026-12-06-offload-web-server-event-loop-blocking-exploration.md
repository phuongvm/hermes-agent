# Exploration: Offload Web-Server Event-Loop Blocking (`ISS-06`)

> **Date**: `2026-12-06`
> **Change Slug**: `offload-web-server-event-loop-blocking`
> **Primary `OPENSPEC_ROOT`**: `O:/workspaces/oss/hermes-agent/openspec` (Single Target Invariant — zero cross-root mirrors)
> **Secondary Spec Roots (Read-Only Cross-Checked)**: `O:/workspaces/oss/hermes-agent/openspec/specs/dashboard-auth/spec.md`, `O:/workspaces/oss/hermes-agent/openspec/specs/vaultwarden-credential-ladder/spec.md`, `O:/workspaces/openspec/specs/`
> **Incident Source**: `O:/workspaces/_config/agent4070/hermes/logs/errors.log` (`2026-12-06 06:16:05` – `14:24:28`), RCA Section 4 (`ISS-06`)
> **Watchdog Reporter**: `tui_gateway/ws.py:343-420` (`_watch_loop` / `_tick`, `event loop stalled %.1fs (GIL pressure suspected) | loop_stack=...`)

---

## 1. Empirical Stall Inventory (All 31 Events from `errors.log`, 2026-12-06)

Every `event loop stalled` warning recorded on `2026-12-06` in `O:/workspaces/_config/agent4070/hermes/logs/errors.log` was extracted and classified with zero omission.

**Process Split (`31` total, `5.3s – 42.9s`):**
- `hermes_cli.web_server`: **17 stalls** (`5.9s – 42.9s`) — **12** carry application Python stack frames (100% map to 3 deterministic synchronous I/O clusters below); **5** occur in `selector_events` / unsampled during host-wide freezes.
- `gateway.run`: **14 stalls** (`5.3s – 26.4s`) — out of scope for this web-server/auth change and transparently tracked in §1.3 for follow-up.

### 1.1 In-Scope `hermes_cli.web_server` Stall Breakdown (`17` Stalls)

| Cluster | Count | Duration Range | Exact Log Entries (`#`, timestamp, duration) | Root Cause Stack (`file:line`) |
| :--- | :---: | :---: | :--- | :--- |
| **A. Auth Token Verification on Event Loop** | **5** | `5.9s – 20.0s` | `#03` 06:18:31 (`5.9s`), `#04` 06:18:40 (`6.5s`), `#05` 06:19:20 (`20.0s`), `#25` 08:12:12 (`9.5s`), `#29` 11:32:34 (`12.0s`) | `web_server.py:525:_dashboard_auth_gate` → `dashboard_auth/middleware.py:366:gated_auth_middleware` → `middleware.py:274:_serve_bearer` → `middleware.py:169:_verify_access_token` → `request_utils.py:152:scan_session_providers` → `plugins/dashboard_auth/self_hosted/__init__.py:148:verify_session` → `plugins/dashboard_auth/self_hosted/sessions.py:108/115:verify` → `sessions.py:36/51:_connection` → `sqlite_safe_read.py:191/193:connect_tracked` → `_canonical_db_path` → `_key` → `Path.resolve` → `ntpath.realpath` |
| **B. Profile & Secret Scope Construction on Event Loop** | **3** | `6.0s – 8.2s` | `#01` 06:16:05 (`6.8s`), `#19` 06:44:08 (`8.2s`), `#23` 06:45:05 (`6.0s`) | `web_server.py:505:_plugin_api_runtime_gate` → `web_server_plugin_profiles.py:201:plugin_request_scope` → `web_server_profiles.py:251/262:_config_profile_scope` → (`Path.resolve` / `ntpath.realpath` OR `tui_gateway/launch_profile_policy.py:262:launch_secret_scope` → `agent/secret_scope.py:472/503:build_profile_secret_scope` → `load_env_file` / `managed_scope.py:172:load_managed_env` → `_cached_read` → `Path.stat`) |
| **C. Plugin Consent, Config Cache Signature & `deepcopy` on Event Loop** | **4** | `6.0s – 17.9s` | `#09` 06:21:32 (`17.9s`), `#10` 06:21:44 (`9.4s`), `#12` 06:28:35 (`6.0s`), `#28` 10:41:48 (`6.5s`) | `web_server_dashboard.py:1083:_plugin_api_request_refused` → `_plugin_consent_withheld:1060` → `_plugin_enable_sets_here:1044` → `config.py:1863:load_config_readonly` → `config.py:2310:_load_config_impl` → `config.py:1991/2004/2017:_load_config_cache_sig` (`config_cache_version`/`Path.stat`/`Path.is_file`); `#12` `copy.deepcopy` on loop (e.g., `web_server.py:268:is_startup_ready -> load_config()` or uncached config copy) |
| **D. Selector / Keepalive / Host-Wide Freeze Symptoms** | **5** | `7.4s – 42.9s` | `#07` 06:19:30 (`8.6s`), `#16` 06:29:50 (`42.9s`, unsampled), `#18` 06:30:17 (`24.2s`), `#21` 06:44:43 (`24.7s`), `#22` 06:44:52 (`7.4s`) | `selector_events._accept_connection2`, `websockets_sansio_impl.send_keepalive_ping -> selector_events.write`, `selector_events._read_ready__data_received`. `#16`/`#18`/`#21` coincide to the second with `gateway.run` stalls `#14`/`#17`/`#20`, reflecting host-wide Windows disk/AV/GIL freeze amplified by blocking calls on the loop. |

### 1.2 Complete AST Audit of Remaining Synchronous Blocking Sites on the Web-Server Event Loop

Static AST inspection of `hermes_cli/web_server*.py`, `hermes_cli/web_routers/*.py`, and `hermes_cli/dashboard_auth/*.py` confirmed every `async def` call site executing Clusters A–C directly on the event loop:

1. **Cluster A (`_verify_access_token` / `verify_session` on event loop)**:
   - `hermes_cli/dashboard_auth/middleware.py:274` (`async def _serve_bearer`) — calls `_verify_access_token(...)` synchronously.
   - `hermes_cli/dashboard_auth/middleware.py:335` (`async def gated_auth_middleware`, `/api/plugins/` `query_token`) — calls `_verify_access_token(...)` synchronously.
   - `hermes_cli/dashboard_auth/middleware.py:397` (`async def gated_auth_middleware`, session cookie `at`) — calls `_verify_access_token(...)` synchronously.
   - `hermes_cli/web_server_chat.py:327` (`_ws_auth_reason`, called directly on the event loop by `async def _ws_gate` at `web_server_chat.py:468` for `/api/console`, `/api/pty`, `/api/host-terminal`, and via sync `_ws_auth_ok` from `web_routers/chat_ws.py:110`, `web_routers/audio.py:540,632`, `web_server_plugin_profiles.py:300`) — calls `_verify_access_token(...)` synchronously on WebSocket `?token=` upgrades.
   - Contrast: `middleware.py:404` (`_attempt_refresh`) and `web_routers/status.py:872` (`peek_session`) **already** offload via `await run_in_threadpool(...)`.
   - Inside `plugins/dashboard_auth/self_hosted/sessions.py:32-56,104-118`, **every read-only `OIDCSessionStore.verify()`** invokes `_connection()`, which performs `self.path.parent.mkdir(...)`, `self.path.touch(mode=0o600, exist_ok=True)` (mutates file metadata / triggers Windows Defender scan on every HTTP request!), `connect_tracked()` (`PRAGMA database_list` + `Path.resolve()`/`ntpath.realpath` under global `_live_lock`), and 3 DDL statements (`CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`).
   - Inside `plugins/dashboard_auth/_shared.py:323-355` (`JwtOAuthProvider.verify_session`), cold OIDC discovery / JWKS lookup executes synchronous `httpx.get` network I/O.

2. **Cluster B (`_config_profile_scope` / `plugin_request_scope` on event loop)**:
   - `hermes_cli/web_server_profiles.py:251`: `profile_dir.resolve() == process_home.resolve()` executes raw `ntpath.realpath` per request (note `agent/secret_scope.py:548` `#145022` already banned raw `Path.resolve()` on the event loop in favor of `hermes_home_key(...)`).
   - `hermes_cli/web_server_profiles.py:252-262`: synchronously runs `hydrate_profile_secret_sources(scoped)` (takes `_SECRET_SOURCE_CACHE_LOCK`, may spawn external secret CLI / plugin discovery) and `build_profile_secret_scope(scoped)` / `launch_secret_scope(process_home)` (reads `.env`, stats `managed/.env` via `load_managed_env`, expands `${VAR}` templates).
   - Direct event-loop `async def` callers:
     - `hermes_cli/web_server.py:505` (`_plugin_api_runtime_gate` → `with plugin_request_scope(request.scope):`)
     - `hermes_cli/web_server_dashboard.py:1118,1146` (`PluginApiWebSocketGate.__call__` → `with _native_ws_scope(scope), plugin_request_scope(scope):`)
     - `hermes_cli/web_server_dashboard.py:1167` (`_plugin_route_secret_scope` → `with _config_profile_scope(profile):` — **double-enters** `_config_profile_scope` on every `/api/plugins/*` request right after `_plugin_api_runtime_gate`!)
     - `hermes_cli/web_server_dashboard.py:1334` (`_PluginApiHotMount.__call__` → `with plugin_request_scope(scope):`)
     - `hermes_cli/web_routers/status.py:1307,1631` (`get_status`, `get_logs`)
     - `hermes_cli/web_routers/actions.py:344` (`check_hermes_update`)
     - `hermes_cli/web_routers/audio.py:232` (`get_elevenlabs_voices`)
     - `hermes_cli/web_routers/cron.py:825` (`get_cron_delivery_targets`)
     - `hermes_cli/web_routers/files.py:1311` (`fs_write_text`)
     - `hermes_cli/web_routers/messaging.py:717,786` (`start_whatsapp_onboarding`, `apply_whatsapp_onboarding`)
     - *(Explicitly NOT migrated — already off-loop synchronous callers)*: `hermes_cli/web_routers/oauth.py:433` passes `scope=lambda: _config_profile_scope(...)` into synchronous generator `anon_auth.run_sign_in(...)` executed off-loop via `_httpx_call` (`asyncio.to_thread` at `oauth.py:104-114`), and `hermes_cli/web_server_oauth.py:545` executes inside synchronous background thread `_profile_device_poller`. Both MUST remain on synchronous `_config_profile_scope`.

3. **Cluster C (`_plugin_api_request_refused`, plugin discovery `is_dir`, `_load_config_cache_sig`, and `is_startup_ready`)**:
   - `hermes_cli/web_server_dashboard.py:1079-1083`: `async def _plugin_api_request_refused` already awaits `asyncio.to_thread(rescanned_plugin, ...)` at line 1082, but synchronously calls `_get_dashboard_plugins()` (line 1079 — runs `Path(p["_dir"]).is_dir()` per plugin at `web_server.py:859`!) AND `_plugin_consent_withheld(...)` (line 1083 → `_plugin_enable_sets_here()` → `load_config_readonly()` → `_load_config_cache_sig()` which performs **6 synchronous `is_file()`/`stat()` calls** per request!).
   - `hermes_cli/web_server_dashboard.py:1170`: `in_process_router_refused(name)` → `secondary_plugin(name)` → `profile_dashboard_plugins(home)` runs `Path.is_dir()` / `_scan_profile_plugins()` synchronously on the event loop.
   - `hermes_cli/web_server_plugin_profiles.py:264` (`async def forward_secondary_plugin_request`) and `hermes_cli/web_server_plugin_profiles.py:296` (`async def refuse_secondary_plugin_socket`) both call synchronous `_secondary_hosted_plugin(name)` (which invokes `profile_dashboard_plugins` / filesystem checks) directly on the event loop.
   - `hermes_cli/web_server.py:256-276`: `is_startup_ready()` calls `load_config()` (which executes a full `copy.deepcopy` of the entire config dict!) on every request arriving during the startup grace period (`_startup_ready == False`).

### 1.3 Out-of-Scope `gateway.run` Stalls (`14` Stalls — Disclosed Transparently)

For full operational transparency, the remaining `14` stalls originated in `gateway.run` (not `hermes_cli.web_server` / `dashboard_auth`) and are **explicitly outside this change's scope**:
- `6` in `windows_events.py:778:_poll` (`#02` 6.3s, `#08` 13.1s, `#13` 8.4s, `#20` 25.1s, `#24` 5.9s, `#27` 5.7s) + `1` `proactor_events._call_connection_lost` (`#17` 12.6s) + `1` unsampled (`#11` 5.3s).
- `3` in sync `httpcore` / `hermes_bootstrap._socket_racer -> socket.getaddrinfo` (`#26` 10.1s, `#30` 10.9s, `#31` 14.4s) — recommended for a separate gateway async-HTTP follow-up.
- `1` in `plugins/platforms/buzz/adapter.py:641:_run_cli -> _exec_buzz -> terminal_backends/local.py:407:hermes_subprocess_env -> config.py:3806:_platform_manifest_paths` (`#06` 9.3s) — note `_exec_buzz` is already `async def`; only `hermes_subprocess_env` ran on the gateway loop.
- `1` in `hermes_constants.py:799:_iter_real_home_candidates -> importlib._path_stat` (`#14` 26.4s).
- `1` in `gateway/run_profile_reconcile.py:204:reconcile_served_profiles -> named_profile_is_live -> Path.is_dir` (`#15` 6.3s).

---

## 2. Current Blocking Architecture vs. Target Off-Loop Architecture

```mermaid
flowchart TD
    Req["HTTP / WS Request"] --> Auth["gated_auth_middleware (EVENT LOOP)"]
    Auth -->|"SYNC SQLite + touch + DDL + realpath + JWKS HTTP"| Verify["_verify_access_token -> scan_session_providers -> OIDCSessionStore.verify"]
    Auth --> Gate["_plugin_api_runtime_gate (EVENT LOOP)"]
    Gate -->|"SYNC realpath + .env + managed/.env + Vaultwarden"| Scope1["plugin_request_scope -> _config_profile_scope"]
    Gate -->|"SYNC 6x stat/is_file + is_dir per plugin"| Refused["_plugin_api_request_refused -> _plugin_consent_withheld -> load_config_readonly"]
    Gate --> Dep["_plugin_route_secret_scope (EVENT LOOP)"]
    Dep -->|"SECOND SYNC _config_profile_scope + in_process_router_refused"| Scope2["_config_profile_scope (duplicate work!)"]
    Verify -.->|"Blocks loop 5.9s-20.0s"| Stall["Watchdog: event loop stalled"]
    Scope1 -.->|"Blocks loop 6.0s-8.2s"| Stall
    Refused -.->|"Blocks loop 6.5s-17.9s"| Stall
```

### Target Deep-Module Architecture

```mermaid
flowchart TD
    Req["HTTP / WS Request"] --> Auth["gated_auth_middleware (async)"]
    Auth -->|"await run_in_threadpool + in-flight verify_singleflight"| AuthWorker["Worker Thread: _verify_access_token -> OIDCSessionStore._read_connection (no touch/DDL/realpath)"]
    Auth --> Gate["_plugin_api_runtime_gate (async)"]
    Gate -->|"async with async_plugin_request_scope"| PrepScope["ProfileScopeResolver (TTL + generation + singleflight off-loop prepare)"]
    PrepScope -->|"Phase 1: worker thread prepares (profile_dir, scoped, secrets)"| ScopeWorker["Worker Thread: hermes_home_key + hydrate + build_profile_secret_scope"]
    PrepScope -->|"Phase 2: event loop binds ContextVars + task-local prepared record"| LoopBind["Event Loop: set_hermes_home_override + set_secret_scope (0 I/O)"]
    LoopBind --> Refused["await _plugin_api_request_refused (off-loop consent + TTL/gen cache)"]
    Refused --> Dep["_plugin_route_secret_scope (reuses task-local prepared scope: 0 I/O!)"]
```

---

## 3. Deep-Module & Seam Evaluation (`codebase-design` Framework)

| Module | Interface (Narrow Surface) | Deep Implementation Hidden Inside | Seam & Adapters | Deletion Test |
| :--- | :--- | :--- | :--- | :--- |
| **`ProfileScopeResolver` (`async_config_profile_scope` / `async_plugin_request_scope` in `hermes_cli/web_server_profiles.py`)** | `async with async_config_profile_scope(profile, *, named=False) as scoped:` + `invalidate_profile_scope_cache(home=None)` | Two-phase prepare-off-loop / bind-on-loop lifecycle; `hermes_home_key` canonical comparison; generation-versioned (`env_file_generation`, `config_write_generation`, `secret_source_generation`, `managed_cache_generation`, `multiplex_active`) + bounded-TTL cache; in-flight singleflight coalescing; task-local prepared-scope reuse (`agent.prepared_scopes` pattern) so nested `_config_profile_scope` re-entries do zero I/O; LIFO cancellation-safe `ContextVar` reset. | Seam between async ASGI middleware/routes and sync `secret_scope` / `env_loader` / `managed_scope`. Adapters: production worker pool (`run_in_threadpool`) vs synchronous test/sync-caller `_config_profile_scope` adapter. | Deleting it forces all 14+ async middleware/route sites to duplicate `ContextVar` copy/rebind bugs, cache invalidation, and singleflight locks. Earns its keep. |
| **`AccessTokenVerifier` (`verify_access_token_async` + `_ws_auth_reason_async` / `_ws_auth_ok_async` + `verify_singleflight` in `hermes_cli/dashboard_auth/middleware.py`, `request_utils.py`, `web_server_chat.py`)** | `await verify_access_token_async(request, *, access_token, provider_hint=None, audit=True) -> Optional[Session]` + `await _ws_auth_reason_async(...)` | Offloads `scan_session_providers` to worker pool (`run_in_threadpool` — isolated from `asyncio` default executor per `#95559`); coalesces concurrent in-flight verifications for the same `(provider_identity, sha256(token))` with **zero post-completion TTL** so revocation/outages remain 100% immediate; preserves 503 `ProviderError` semantics and audit logging across HTTP middleware and all WebSocket gates (`_ws_gate` + `_ws_auth_ok_async`). | Seam between async HTTP/WS gates (`gated_auth_middleware`, `_serve_bearer`, `_ws_gate`, `_ws_auth_ok_async`) and sync `DashboardAuthProvider.verify_session` adapters (`self_hosted`, `nous`, `basic`, `session_token`, `drain`). | Deleting it leaves 5+ async entrypoints either stalling the loop or repeating threadpool + singleflight + `ProviderError` handling. Earns its keep. |
| **`OIDCSessionStore._read_connection` (`plugins/dashboard_auth/self_hosted/sessions.py`)** | Existing `OIDCSessionStore.verify(access_token)` interface unchanged | Separates read-only verification connection from write `_connection()` (eliminating per-verify `mkdir`, `touch`, and 3× DDL); resolves and caches canonical `tracking_path` once per store instance so `connect_tracked(..., tracking_path=...)` avoids `PRAGMA database_list` + `ntpath.realpath` under `_live_lock` on every read; falls back to schema init only if `OperationalError("no such table")` occurs. | Internal seam inside `OIDCSessionStore` (read path vs write path) keeping `connect_tracked` monkeypatchable for `test_database_outage_is_not_session_expiry`. | Deleting it brings back 4 blocking Windows syscalls + DDL locks per HTTP request. Earns its keep. |
| **`PluginConsentEvaluator` (`_plugin_api_request_refused` / `_plugin_enable_sets_cached` in `hermes_cli/web_server_dashboard.py`)** | Existing `async def _plugin_api_request_refused(name: str) -> bool` + `async def _is_in_process_router_refused_async(name: str) -> bool` | Offloads `_get_dashboard_plugins()`, `rescanned_plugin()`, `_plugin_consent_withheld()`, and `in_process_router_refused()` into a single off-loop worker call (preserving bound `ContextVar`s via `run_in_threadpool`); caches `(enabled_set, disabled_set)` per `(hermes_home_key, config_write_generation)` with short TTL + singleflight so 6× `_load_config_cache_sig` stats do not run per poll. | Seam between HTTP/WS plugin gates and `hermes_cli.config.load_config_readonly` / filesystem discovery. | Deleting it duplicates off-loop offloading and config-sig stat avoidance across HTTP gate, WS gate, hot-mount, and route dependency. Earns its keep. |

---

## 4. Critical Engineering Invariants & Red-Team Analysis

### 4.1 ContextVar Propagation Across `run_in_threadpool` / `asyncio.to_thread`
- **Trap**: Entering `with _config_profile_scope(profile):` inside `asyncio.to_thread(...)` mutates `HERMES_HOME` and `_SECRET_SCOPE` only inside the worker's *copied* `contextvars.Context`, which is **discarded** when the worker returns! The event-loop task would remain unscoped and fail closed with `UnscopedSecretError` (or leak the launch profile's secrets!).
- **Invariant**: Strict **Two-Phase Split**:
  1. **Phase 1 (Worker Thread)**: Pure preparation — resolve `profile_dir`, determine `scoped`, call `activate_multi_profile_hosting()`, `hydrate_profile_secret_sources(scoped)`, and compute `secrets: dict[str, str]`. Returns an immutable preparation tuple `(profile_dir, scoped, secrets_copy, generation)`. Mutates zero caller ContextVars.
  2. **Phase 2 (Event Loop Task)**: Pure in-memory binding — `set_hermes_home_override(str(profile_dir))` + `set_secret_scope(secrets_copy, profile_home=...)` + task-local prepared record. Subsequent `await call_next(request)` and any downstream `await asyncio.to_thread(...)` / `run_in_threadpool(...)` inherit the bound ContextVars automatically via Python's `contextvars.copy_context()`. Teardown runs unconditionally in `finally:` in LIFO order on the same task even under `asyncio.CancelledError`.

### 4.2 Executor Isolation (`#95559` Parity)
- `tests/hermes_cli/test_web_server_executor_isolation.py` proves control-plane routes (`/api/status`, `/api/profiles`, `/api/tools/toolsets`) MUST stay responsive even when `loop.set_default_executor(pool)` is wedged (`max_workers=1` occupied).
- Starlette's `run_in_threadpool` dispatches via `anyio.to_thread.run_sync` (AnyIO's dedicated worker limiter, completely independent of `asyncio`'s default executor). Using `run_in_threadpool` (or a dedicated bounded `ThreadPoolExecutor` for auth/scope preparation) guarantees auth verification, profile-scope preparation, and plugin consent checks NEVER wedge behind a saturated default executor!

### 4.3 Cache Safety, Invalidations & Fail-Closed Secret-Scope Guarantees
1. **OIDC Access Token Verification (`verify_singleflight`)**:
   - **In-flight-only coalescing (0s post-completion TTL)** keyed by `(id(provider), sha256(access_token).digest())` (raw tokens are NEVER stored as dict keys; holding `provider` reference prevents `id()` reuse).
   - **Why 0s post-completion TTL?** Guarantees immediate revocation on `logout` / `revoke_session` (including across instances or CLI tools) AND preserves `test_database_outage_is_not_session_expiry` (a DB lock immediately raises `ProviderError` → HTTP 503 rather than returning stale cached validity).
   - **Exception/Cancel State Machine**: Exceptions (`ProviderError`, unexpected errors) and cancellations are NEVER cached; the flight entry is cleaned up in `finally:` once `users == 0`; a waiter cancelling never cancels the shared worker if other waiters exist (or cleanly removes the flight on last waiter exit).
2. **Profile Secret Scope Cache (`_PROFILE_SCOPE_CACHE`)**:
   - Keyed by `(resolved_home_key, is_secondary, multiplex_active)` with composite generation guard `(env_file_generation(), config_write_generation(), secret_source_generation(), managed_cache_generation())` and short module-constant TTL (`_PROFILE_SCOPE_CACHE_TTL_S = 2.0`, `_PROFILE_SCOPE_CACHE_TTL_UNDER_PYTEST = 0.0` — strictly internal constants, zero new `HERMES_*` env vars per `AGENTS.md` / `HX002`; `0.0` disables TTL reuse while retaining in-flight singleflight + per-request task reuse).
   - **Fail-Closed & Mutation Isolation**:
     - Every bind receives a fresh shallow copy `dict(cached_secrets)` so in-place updates (e.g., `refresh_installed_secret_scope`) never poison the cache or sibling requests.
     - Secondary profiles ALWAYS call `activate_multi_profile_hosting()` before returning, and `multiplex_active` is part of the cache key so a pre-multiplex launch snapshot is NEVER served after activation.
     - Unknown or invalid profiles (`HTTPException(400/404)`) are NEVER cached positively or negatively (preventing stale 404s right after `POST /api/profiles`).
     - In-process writers (`invalidate_env_file_cache`, `config_backend` writes, `reset_secret_source_cache`, `invalidate_managed_cache`) bump generation counters → **0ms staleness**.
     - Under pytest (where tests frequently overwrite `tmp_path/.env` directly via `Path.write_text()` between consecutive requests without calling `invalidate_env_file_cache`), effective TTL defaults to `_PROFILE_SCOPE_CACHE_TTL_UNDER_PYTEST = 0.0` when `PYTEST_CURRENT_TEST` is set unless explicitly `monkeypatch`ed in TTL tests (matching `managed_scope._under_pytest()` precedent and respecting `HX002`).
     - Singleflight slot contract: One in-flight worker per `(resolved_home_key, is_secondary, generation)`. In-flight future/lock stays registered until the worker's `finally:` exits (`no-replacement-while-running`); if a generation bump occurs mid-flight, the completing worker discards publication rather than writing stale secrets under a newer generation.
3. **Plugin Consent Enable-Sets Cache**:
   - Keyed by `(hermes_home_key(home), config_write_generation())` with short module-constant TTL (`_PLUGIN_CONSENT_CACHE_TTL_S = 2.0`, `_PLUGIN_CONSENT_CACHE_TTL_UNDER_PYTEST = 0.0` under `PYTEST_CURRENT_TEST` unless `monkeypatch`ed — zero new `HERMES_*` env vars per `HX002`), invalidated immediately on any `config_write_generation()` bump.
   - Always returns fresh `set` copies so callers cannot mutate cached sets.
   - Unreadable config still fails closed (empty `enabled` set → user plugins refused).
4. **Honcho / Commander Constraints Preserved Verbatim**:
   - `_resolve_session_token()` (`$HERMES_HOME/.dashboard_session_token`, `0600`) untouched.
   - `is_startup_ready()` HTTP 503 (`Retry-After: 3`) in `auth_middleware` and `gated_auth_middleware` preserved verbatim; internal config read switches from `load_config()` (full `deepcopy`) to `load_config_readonly()` (zero `deepcopy`) while preserving `dashboard.startup_grace_seconds` override semantics.
   - Single-owner / SSO posture (`_auto_sso_response`, `self_hosted` host-home ownership, `RadarIpPolicyMiddleware` pure ASGI contract, `AuthBodyLimitMiddleware`) untouched.
   - Anti-thundering-herd discipline extended to auth verification bursts, profile scope fan-out, and plugin polling bursts (`refreshProfiles` / `/api/profiles` coalescing via `web_read_coalescing.coalesced_read` preserved).

---

## 5. Blast-Radius Cross-References (KB & Specs)

- **`openspec/specs/dashboard-auth/spec.md`** (Authoritative On-Disk): Must preserve `Persistent Dashboard Session Token Resolution`, `Startup Grace Period with 503 Response`, `Host Auth Provider Process-Home Ownership`, `Middleware Transparent Recovery on Expired ID Token`, `Foreign Key ID Must Not Trigger Provider Unreachable`, and `Self-Hosted OIDC Cryptographic Session TTL Extension`.
- **`openspec/specs/vaultwarden-credential-ladder/spec.md`** (Authoritative On-Disk): Secondary-profile hydration (`hydrate_profile_secret_sources`) invokes Vaultwarden/secret-source plugins; offloading it to a worker thread preserves zero-plaintext hydration into memory and fail-closed semantics without stalling the event loop.
- **KB Blast-Radius Docs (Coordinator Pre-Fetched, Tier 1 Aid)**:
  - `workspaces-openspec:openspec/exploration/2026-11-01-hermes-security-protection-exploration` — Layer 1 Web Dashboard & Listener Boundary (`web_server_boundary.py`, `dashboard_auth/middleware.py`, `request_utils.py`).
  - `hermes-agent-openspec:openspec/change/active/hermes-security-hardening-p0-p1` — Pure ASGI middleware contract (`RadarIpPolicyMiddleware` handles HTTP + WS scopes; middleware registration order in `web_server.py` MUST NOT change).
  - `hermes-agent-openspec:openspec/spec/fleet-cloudflare-oidc-dashboard-endpoint` — Zero-plaintext Vaultwarden secret hydration into memory (`dashboard_auth/self_hosted`).

---

## 6. Exit Gate Verdict

Root cause is empirically proven across all `12 / 12` application-attributed `hermes_cli.web_server` event-loop stalls (`5.9s – 20.0s`) from `2026-12-06` `errors.log`, with exact `file:line` pinpointing and `codebase-design` deep-module seams defined. Ready to proceed to **Stage 1B** (`proposal.md`, delta `specs/`, `design.md`, and `tasks.md`).
