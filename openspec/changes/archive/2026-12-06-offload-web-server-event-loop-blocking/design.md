# Design: Offload Web-Server Event-Loop Blocking (`ISS-06`)

## 1. Context & Problem Statement

Empirical analysis of all `31` `event loop stalled` warnings in `O:/workspaces/_config/agent4070/hermes/logs/errors.log` on `2026-12-06` (`explorations/2026-12-06-offload-web-server-event-loop-blocking-exploration.md`) proved that **`12 / 12` application-attributed `hermes_cli.web_server` stalls (`5.9s – 20.0s`)** come from three blocking clusters executing synchronously on the single asyncio event-loop thread:

1. **Cluster A (`5` stalls, `5.9s – 20.0s`)**: `_verify_access_token` → `scan_session_providers` → `OIDCSessionStore.verify()` running SQLite `mkdir` + `touch` + `connect_tracked` (`PRAGMA database_list` + `ntpath.realpath` under `_live_lock`) + 3× DDL (`CREATE TABLE/INDEX IF NOT EXISTS`) on every HTTP request, plus cold JWKS HTTP calls for JWT providers.
2. **Cluster B (`3` stalls, `6.0s – 8.2s`)**: `_config_profile_scope` / `plugin_request_scope` running raw `Path.resolve()` (`ntpath.realpath`), `hydrate_profile_secret_sources`, `build_profile_secret_scope`, `load_env_file`, and `load_managed_env` (`Path.stat`) on the event loop—and entering `_config_profile_scope` **twice** on every `/api/plugins/*` request.
3. **Cluster C (`4` stalls, `6.0s – 17.9s`)**: `_plugin_api_request_refused` calling `_get_dashboard_plugins()` (`Path.is_dir` per plugin) and `_plugin_consent_withheld()` → `load_config_readonly()` → `_load_config_cache_sig()` (6× `stat`/`is_file` calls) on the event loop, alongside `in_process_router_refused`, `_secondary_hosted_plugin`, and `is_startup_ready()` calling `load_config()` (full `copy.deepcopy`).

This design uses `codebase-design` deep-module principles (**Module**, **Interface**, **Implementation**, **Depth**, **Seam**, **Adapter**, **Leverage**, **Locality**) to move every blocking filesystem, SQLite, secret-hydration, and network operation off the event loop while preserving every security, fail-closed, ContextVar, and executor-isolation invariant.

---

## 2. Deep-Module Architecture & Seams

### 2.1 Module Topology & Interfaces

| Module | Interface | Implementation Depth Hidden | Seam & Adapters |
| :--- | :--- | :--- | :--- |
| **`ProfileScopeResolver`** (`hermes_cli/web_server_profiles.py`, `hermes_cli/web_server_plugin_profiles.py`) | `async with async_config_profile_scope(profile, *, named=False) as scoped:`<br>`async with async_plugin_request_scope(scope):`<br>`invalidate_profile_scope_cache(home=None)` | Two-phase prepare-off-loop / bind-on-loop lifecycle; `hermes_home_key` canonical comparison; generation-guarded TTL cache + per-key singleflight; task-local prepared record (`_PREPARED_WEB_SCOPE`) so nested entries do zero I/O; LIFO cancellation-safe `ContextVar` restore. | **Seam**: async ASGI middleware/routes ↔ sync `secret_scope` / `env_loader` / `managed_scope`. **Adapters**: `run_in_threadpool` off-loop worker adapter vs synchronous `_config_profile_scope` adapter (which checks task-local prepared cache on-loop before falling back to sync build for worker-thread callers). |
| **`AccessTokenVerifier`** (`hermes_cli/dashboard_auth/middleware.py`, `hermes_cli/dashboard_auth/request_utils.py`, `hermes_cli/web_server_chat.py`) | `await verify_access_token_async(request, *, access_token, provider_hint=None, audit=True) -> Optional[Session]`<br>`await _ws_auth_reason_async(ws, *, allow_internal=False, socket=None) -> tuple[Optional[str], str]`<br>`await _ws_auth_ok_async(ws, *, allow_internal=False, socket=None) -> bool` | AnyIO `run_in_threadpool` dispatch (isolated from `asyncio` default executor); in-flight-only singleflight (`verify_singleflight`) keyed by `(id(provider), sha256(token).digest())` with **0s post-completion TTL**; `ProviderError` 503 aggregation and audit callback preservation across HTTP middleware and all WebSocket gates (`_ws_gate` + `_ws_auth_ok_async`). | **Seam**: async HTTP/WS gates ↔ sync `DashboardAuthProvider.verify_session` adapters (`self_hosted`, `nous`, `basic`, `session_token`, `drain`). |
| **`OIDCSessionStoreReadPath`** (`plugins/dashboard_auth/self_hosted/sessions.py`) | Existing `OIDCSessionStore.verify(access_token) -> Optional[Session]` interface unchanged | Dedicated `_read_connection()` (no `mkdir`, no `touch`, no 3× DDL on steady-state reads); cached canonical `_tracking_path` resolved once per store instance and passed as `connect_tracked(self.path, tracking_path=self._tracking_path, ...)`; one-time fallback on `OperationalError("no such table")` if DB is empty/uninitialized; `ProviderError` wrapping preserved. | **Internal Seam**: read connection adapter vs write connection adapter inside `OIDCSessionStore`, preserving module-level `connect_tracked` seam for outage tests (`test_database_outage_is_not_session_expiry`). |
| **`PluginConsentEvaluator`** (`hermes_cli/web_server_dashboard.py`, `hermes_cli/web_server_plugin_profiles.py`) | Existing `async def _plugin_api_request_refused(name: str) -> bool`<br>`async def _in_process_router_refused_async(name: str) -> bool`<br>`invalidate_plugin_consent_cache(home=None)` | Single off-loop worker evaluation combining `_get_dashboard_plugins()`, `rescanned_plugin()`, and `_plugin_consent_withheld()`; generation-versioned `(hermes_home_key, config_write_generation)` enable-sets cache with bounded TTL and fail-closed error handling; off-loop `_secondary_hosted_plugin()` in `forward_secondary_plugin_request`. | **Seam**: HTTP/WS plugin gates ↔ `load_config_readonly` / filesystem plugin discovery adapters. |

---

## 3. ContextVar Propagation Invariants Across Worker Threads

### 3.1 Why Direct `asyncio.to_thread(_config_profile_scope)` Is Broken

Python's `asyncio.to_thread` and Starlette's `run_in_threadpool` (`anyio.to_thread.run_sync`) copy the calling task's `contextvars.Context` (`contextvars.copy_context()`) into the worker thread. Any `ContextVar.set()` inside the worker mutates only the worker's copy and vanishes when the coroutine resumes on the event loop.

### 3.2 Two-Phase Prepare-Off-Loop / Bind-On-Loop Protocol

```mermaid
sequenceDiagram
    participant Loop as Event Loop Task (ASGI Request)
    participant Pool as AnyIO Worker Pool (run_in_threadpool)
    participant Cache as _PROFILE_SCOPE_CACHE + Singleflight
    participant CV as Task ContextVars (HERMES_HOME, SECRET_SCOPE, PREPARED)

    Loop->>CV: 1. Check task-local prepared record (weakref task + generation)
    alt Task-local hit (e.g., _plugin_route_secret_scope after _plugin_api_runtime_gate)
        Loop->>CV: Bind fresh dict(secrets) + home override (0 I/O, 0 thread hop)
    else Miss: Check in-memory TTL cache (only when TTL > 0 & generation matches & multiplex matches)
        Loop->>Cache: Fast O(1) lock-guarded lookup (zero syscalls)
        alt Cache miss or expired or generation changed
            Loop->>Pool: await run_in_threadpool(_prepare_config_profile_scope, profile, named, ambient_override, process_home)
            Pool->>Cache: Acquire per-key singleflight slot (no-replacement-while-running)
            Pool->>Pool: _resolve_profile_dir + hermes_home_key compare
            Pool->>Pool: If secondary: activate_multi_profile_hosting() + hydrate_profile_secret_sources() + build_profile_secret_scope()
            Pool->>Pool: Else: launch_secret_scope(process_home)
            Pool->>Cache: Publish immutable snapshot ONLY if generation unchanged & no error
            Pool-->>Loop: Return _PreparedWebScope(profile_dir, scoped, dict(secrets), generation)
        end
        Loop->>CV: 2. Phase 2 ON EVENT LOOP: set_hermes_home_override + set_secret_scope + remember_web_prepared
    end
    Loop->>Loop: yield scoped (downstream awaits + run_in_threadpool inherit bound ContextVars!)
    Loop->>CV: 3. finally (LIFO, cancellation-safe): reset_web_prepared, reset_secret_scope, reset_hermes_home_override
```

### 3.3 Mandatory ContextVar Invariants
1. **Same-Task Bind & Reset**: `set_hermes_home_override`, `set_secret_scope`, and `_PREPARED_WEB_SCOPE.set` execute strictly on the entering asyncio task, and their corresponding `reset(...)` calls execute unconditionally inside `finally:` in reverse (LIFO) order—including on `asyncio.CancelledError`, `HTTPException`, or handler exceptions.
2. **Ambient Override Capture Before Worker Hop**: Because `native_profile_scope(request)` (at `web_server.py:572`) sets `HERMES_HOME` override on the outer middleware before `_plugin_api_runtime_gate` runs, Phase 1 reads `ambient_home = get_hermes_home() if get_hermes_home_override() else None` on the event loop (pure ContextVar read, 0 I/O) and passes it explicitly into `_prepare_config_profile_scope` so worker behavior is identical to `_config_profile_scope`.
3. **Sync Re-Entry Fast Path**: Synchronous `_config_profile_scope(profile, named=False)` remains supported for worker-thread callers (`scoped_to_thread`, `config_scoped_to_thread`, sync tests). When entered ON the event loop inside an enclosing `async_config_profile_scope` / `async_plugin_request_scope` for the same `(home_key, is_secondary, generation)` and same `asyncio.current_task()`, it binds a fresh `dict(prepared.secrets)` from the task-local record with **0 I/O**. Off the event loop (`current_task() is None`) or in a spawned child task (weakref mismatch), it bypasses task-local reuse and builds normally.
4. **No Cross-Task Secret Retention**: Task-local records hold `weakref.ref(task)` and prune entries from non-matching tasks on every `set`, identical to `agent/prepared_scopes.py:87-91`, preventing finished tasks or their secret mappings from staying referenced across spawned background tasks.

---

## 4. Cache, Singleflight & Executor Slot State-Machines

### 4.1 `verify_singleflight` (Cluster A — Zero Post-Completion TTL)

- **Key**: `(id(provider), hashlib.sha256(access_token.encode("utf-8")).digest())`. The `provider` object reference is retained inside the active `_VerifyFlight` while in flight so Python cannot recycle `id(provider)`. Raw tokens are never stored as dict keys or logged.
- **State Machine**:
  - **Idle → In-Flight**: First caller creates `_VerifyFlight(event=threading.Event(), users=1, provider=provider)` under `_verify_guard`, releases `_verify_guard`, and runs `provider.verify_session(access_token=token)` on its AnyIO worker thread.
  - **Coalesced Waiter**: Concurrent callers with identical key increment `flight.users += 1` under `_verify_guard`, release `_verify_guard`, and wait on `flight.event.wait()` on their worker thread (never blocking the event loop because each caller entered via `run_in_threadpool`—Wait: even better! To avoid tying up N worker threads for N coalesced HTTP requests during a 20-request burst, coalesce on the **asyncio event loop** using an `asyncio.Future` / `WeakKeyDictionary[AbstractEventLoop, dict[key, _AsyncFlight]]` like `web_read_coalescing.py`, running **only ONE** `run_in_threadpool` worker per in-flight key!!).
  - **STOP & APPRECIATE THAT INSIGHT!**
    - If 20 parallel Desktop requests hit with the same bearer token while SQLite takes 5s:
      - Worker-thread-side `flight.event.wait()` consumes 20 of AnyIO's 40 threads just sleeping!
      - **Event-loop-side async singleflight** (modeled directly on `hermes_cli/web_read_coalescing.py`, using `WeakKeyDictionary[loop, dict[key, asyncio.Task]]` + `asyncio.shield(task)`) consumes **1 single worker thread** for all 20 callers, while the other 19 suspend cleanly on the event loop with 0 thread-pool consumption!
  - **Terminal Transitions (Complete Matrix)**:
    1. **Cold Success (`Session | None`)**: `task` finishes; `finally:` pops `key` from `pending` (0s post-completion TTL — next request after completion re-verifies immediately); all shielded waiters receive `Session | None`.
    2. **Cold Exception (`ProviderError` or unexpected error)**: `finally:` pops `key` from `pending`; exception is never cached; all waiters observe the `ProviderError` (emitting HTTP 503); done-callback retrieves exception so an all-waiters-disconnected failure never logs `Task exception was never retrieved`.
    3. **Single Waiter Cancellation (`asyncio.CancelledError`)**: Because each waiter awaits `asyncio.shield(task)`, one client disconnecting cancels ONLY its own wait, NOT the shared worker task; sibling waiters still receive the result; `pending.pop(key, None)` runs strictly in the worker task's `finally:` (`no-replacement-while-running` — a second worker for the same key cannot start while the first is still running).
    4. **No Post-Completion Cache**: Because `pending.pop(key, None)` removes the entry upon completion, revocation (`revoke_session`), logout, and DB outage (`ProviderError`) are observed with **0ms lag** on the very next request.

### 4.2 `_PROFILE_SCOPE_CACHE` + Async Singleflight (Cluster B)

- **Key**: `(resolved_home_key: str, is_secondary: bool, multiplex_active: bool)`
- **Composite Generation Tuple**:
  ```python
  scope_gen = (
      env_file_generation(),          # agent/secret_scope.py (bumped on .env writes/invalidations)
      config_write_generation(),      # hermes_cli/config_backend.py (bumped on config writes)
      secret_source_generation(),     # NEW monotonic int in hermes_cli/env_loader.py (bumped in reset_secret_source_cache & _hydrate_profile_secret_sources writes)
      managed_cache_generation(),     # NEW monotonic int in hermes_cli/managed_scope.py (bumped in invalidate_managed_cache)
      _profile_scope_manual_gen,      # bumped by invalidate_profile_scope_cache(home=None)
  )
  ```
- **TTL Policy (Strict `HX002` Compliance — Zero New `HERMES_*` Env Vars)**:
  - Internal module constants in `hermes_cli/web_server_profiles.py`: `_PROFILE_SCOPE_CACHE_TTL_S: float = 2.0` and `_PROFILE_SCOPE_CACHE_TTL_UNDER_PYTEST: float = 0.0`. Helper `_effective_profile_scope_cache_ttl_s()` returns `_PROFILE_SCOPE_CACHE_TTL_UNDER_PYTEST` when `"PYTEST_CURRENT_TEST" in os.environ`, else `_PROFILE_SCOPE_CACHE_TTL_S`.
  - No new `HERMES_*` environment variables are introduced (`AGENTS.md` + blocking AST rule `HX002` in `scripts/code_health/py_rules.py` prohibit non-secret `HERMES_*` env vars). Unit tests exercising TTL hit/expiry override `_PROFILE_SCOPE_CACHE_TTL_UNDER_PYTEST` via `monkeypatch.setattr`, while unrelated tests mutating `tmp_path/.env` via raw `Path.write_text()` observe `0.0s` TTL and zero staleness (matching `managed_scope._under_pytest()` precedent).
- **Terminal Transition Matrix & Slot Contract**:
  1. **Hot Cache Hit (`ttl > 0` and `now < entry.expires_at` and `entry.gen == current_gen`)**: Returns `_PreparedWebScope(entry.profile_dir, entry.scoped, dict(entry.secrets), current_gen)` immediately on the event loop with **0 syscalls, 0 worker hops**.
  2. **Cold / Stale Miss + Async Singleflight (`WeakKeyDictionary[loop, dict[key, asyncio.Task]]`)**:
     - First miss creates `task = loop.create_task(_worker())` and stores it in `pending[key]` (`no-replacement-while-running`: `pending.pop(key, None)` executes ONLY in `_worker`'s `finally:` after `run_in_threadpool` returns).
     - Subsequent concurrent callers for the same `key` await `asyncio.shield(task)`, consuming **1 worker thread** for the entire burst.
     - `_worker()` reads `gen_before = _current_scope_generation()` BEFORE calling `await run_in_threadpool(_prepare_config_profile_scope, ...)`.
     - **Success + Generation Unchanged (`gen_before == _current_scope_generation()`)**: Publishes `(profile_dir, scoped, MappingProxyType/frozen dict, now + ttl, gen_before)` into `_PROFILE_SCOPE_CACHE[key]` (bounded LRU `max_entries=64`) and returns fresh `dict(secrets)` per caller.
     - **Success + Generation Bumped Mid-Flight (`gen_before != _current_scope_generation()`)**: Discards cache publication (`no-stale-overwrite`) and still returns the prepared result to the in-flight callers (or triggers fresh build on next call).
     - **Cold Exception (`HTTPException(400/404)`, `ConfigBackendUnavailable`, `OSError`, etc.)**: Never cached; propagated to waiters; `pending.pop(key, None)` in `finally:`; done-callback consumes unhandled exception if all waiters cancelled.
     - **Waiter Cancel**: `asyncio.shield` isolates individual caller disconnects; worker runs to completion and frees its slot in `finally:`.
- **Fail-Closed & Mutation Isolation Guarantees**:
  - `dict(entry.secrets)` is copied on **every** bind, so in-place mutations (`refresh_installed_secret_scope`, `follow_launch_bridged_env`) can never mutate the cache or another concurrent request's scope.
  - Secondary profiles (`scoped is not None`) ALWAYS call `activate_multi_profile_hosting()` before returning; because `multiplex_active` is part of the cache key, activating multiplexing immediately isolates post-activation launch scopes from any pre-activation cached entry.
  - `hermes_home_key(profile_dir) == hermes_home_key(process_home)` replaces raw `profile_dir.resolve() == process_home.resolve()` at `web_server_profiles.py:251`, eliminating per-request `ntpath.realpath` syscalls (aligning with `agent/secret_scope.py:548` `#145022`).

### 4.3 Plugin Consent & Discovery Offload (Cluster C)

- **Off-Loop Combined Gate Helper**:
  - In `hermes_cli/web_server_dashboard.py`, `_plugin_api_request_refused(name)` dispatches a single `await run_in_threadpool(_evaluate_plugin_refused_sync, name)` (which runs `_get_dashboard_plugins()`, optional `rescanned_plugin(home, name)`, and `_plugin_consent_withheld(...)` inside the worker thread with the request's bound `HERMES_HOME` + `secret_scope` ContextVars automatically copied by `run_in_threadpool`).
  - `_plugin_route_secret_scope` (`web_server_dashboard.py:1155-1174`) switches `with _config_profile_scope(profile):` to `async with async_config_profile_scope(profile):` and awaits `run_in_threadpool(in_process_router_refused, name)`.
  - `forward_secondary_plugin_request` (`web_server_plugin_profiles.py:260-265`) and `refuse_secondary_plugin_socket` (`web_server_plugin_profiles.py:292-309`) BOTH await `run_in_threadpool(_secondary_hosted_plugin, name)` before forwarding or closing (and `refuse_secondary_plugin_socket` awaits `_ws_auth_ok_async(socket)` instead of sync `_ws_auth_ok(socket)`).
  - `PluginApiWebSocketGate.__call__` (`web_server_dashboard.py:1108-1124`) switches to `async with _async_native_ws_scope(scope) as admitted, async_plugin_request_scope(scope):` (preserving `RadarIpPolicyMiddleware` and `_ws_request_is_allowed` pure ASGI order).
  - `_PluginApiHotMount.__call__` (`web_server_dashboard.py:1330-1340`) switches `with plugin_request_scope(scope):` to `async with async_plugin_request_scope(scope):`.
- **Enable-Sets Cache (`_PLUGIN_ENABLE_SETS_CACHE`, `HX002`-Compliant)**:
  - Keyed by `(hermes_home_key(get_hermes_home()), config_write_generation())`, using internal module constants `_PLUGIN_CONSENT_CACHE_TTL_S: float = 2.0` and `_PLUGIN_CONSENT_CACHE_TTL_UNDER_PYTEST: float = 0.0` (zero new `HERMES_*` env vars per `HX002`; TTL tests override via `monkeypatch.setattr`).
  - Returns `(set(enabled), set(disabled))` copies on hit.
  - On `load_config_readonly()` exception: returns `(set(), set())` (fail-closed) and does **NOT** cache the failure.
- **Zero-Deepcopy `is_startup_ready()` (`web_server.py:256-276`)**:
  - Replaces `load_config()` with `load_config_readonly()` (zero `copy.deepcopy` on the event loop) while preserving the `dashboard.startup_grace_seconds` default (`30.0`) and exact HTTP `503` + `Retry-After: 3` response in `auth_middleware` and `gated_auth_middleware`.

### 4.4 `OIDCSessionStore._read_connection` (Cluster A Storage Layer)

- In `plugins/dashboard_auth/self_hosted/sessions.py`:
  - Cache `_tracking_path: Optional[str]` lazily resolved once per `OIDCSessionStore` instance (`str(self.path.resolve())`, cleared only if `self.path` is re-pointed) and pass `tracking_path=self._resolved_tracking_path()` into `connect_tracked(...)`. This bypasses `PRAGMA database_list` + `Path.resolve()` inside `sqlite_safe_read._live_lock` on every read while preserving full lock tracking (`_track_key` + `_ReleaseOnClose`)!
  - Split `_connection()` (write path: `mkdir`, `touch`, schema DDL, used by `issue`, `refresh`, `revoke`) from `_read_connection()` (read path used by `verify()`: NO `mkdir`, NO `touch`, NO DDL; checks `self.path.exists()` first so a missing DB returns `None` without creating files; opens via `connect_tracked(self.path, tracking_path=..., timeout=5, isolation_level=None)`).
  - If `verify()` hits `sqlite3.OperationalError` containing `"no such table"` (an empty 0-byte DB file created externally), returns `None` cleanly instead of misreporting a missing schema as a 503 outage; every other `(OSError, sqlite3.Error)` (including `"database locked"` in `test_database_outage_is_not_session_expiry`) still raises `ProviderError("OIDC application session store unavailable")`.

### 4.5 Remaining Async Route & WebSocket Callers

Migrate all remaining direct event-loop `with _config_profile_scope(...)` entries identified in our AST audit to `async with async_config_profile_scope(...)`:
- `hermes_cli/web_routers/status.py:1307,1631` (`get_status`, `get_logs`)
- `hermes_cli/web_routers/actions.py:344` (`check_hermes_update`)
- `hermes_cli/web_routers/audio.py:232` (`get_elevenlabs_voices`)
- `hermes_cli/web_routers/cron.py:825` (`get_cron_delivery_targets`)
- `hermes_cli/web_routers/files.py:1311` (`fs_write_text`)
- `hermes_cli/web_routers/messaging.py:717,786` (`start_whatsapp_onboarding`, `apply_whatsapp_onboarding`)
- *(Deliberately retained as synchronous `_config_profile_scope`)*: `hermes_cli/web_routers/oauth.py:433` (passes `scope=lambda: _config_profile_scope(...)` into synchronous `anon_auth.run_sign_in` executed off-loop via `_httpx_call` / `asyncio.to_thread`) and `hermes_cli/web_server_oauth.py:545` (synchronous background poller thread `_profile_device_poller`).

Migrate all async WebSocket auth upgrade gates in `hermes_cli/web_server_chat.py`, `hermes_cli/web_routers/{chat_ws,audio}.py`, and `hermes_cli/web_server_plugin_profiles.py`:
- Introduce `async def _ws_auth_reason_async(...)` offloading gated `?token=` verification via `verify_access_token_async`, wire `async def _ws_gate` (`web_server_chat.py:468`, protecting `/api/console`, `/api/pty`, `/api/host-terminal`) to `await _ws_auth_reason_async(ws, socket=kind)`, and implement `async def _ws_auth_ok_async(...)` on top of `_ws_auth_reason_async` for `chat_ws.py:110`, `audio.py:540,632`, and `web_server_plugin_profiles.py:300`, keeping synchronous `_ws_auth_reason` / `_ws_auth_ok` intact for any sync callers/tests.

---

## 5. Preserved Security & Operational Invariants

| Invariant / Source | How Preserved |
| :--- | :--- |
| `_resolve_session_token()` (`$HERMES_HOME/.dashboard_session_token`, `0600`) (`openspec/specs/dashboard-auth/spec.md`, Honcho) | Untouched (`hermes_cli/web_server_session_token.py` & `web_server.py:229-243`). |
| `is_startup_ready()` HTTP `503` + `Retry-After: 3` (`openspec/specs/dashboard-auth/spec.md`, Honcho) | Exact status, body (`server_initializing`), and `Retry-After: 3` preserved; only internal `load_config()` → `load_config_readonly()`. |
| Pure ASGI middleware & registration order (`RadarIpPolicyMiddleware`, `AuthBodyLimitMiddleware`, `PluginApiWebSocketGate`) (`hermes-agent-openspec:openspec/change/active/hermes-security-hardening-p0-p1`) | Zero middleware registration reordering; `PluginApiWebSocketGate` remains pure ASGI. |
| Layer 1 Web Dashboard & Listener Boundary (`workspaces-openspec:openspec/exploration/2026-11-01-hermes-security-protection-exploration`) | `host_header_middleware`, `web_server_boundary.py`, `cookie_origin_is_allowed`, and `is_safe_next_path` remain unmodified. |
| Zero-plaintext Vaultwarden secret hydration into memory (`openspec/specs/vaultwarden-credential-ladder/spec.md`, `hermes-agent-openspec:openspec/spec/fleet-cloudflare-oidc-dashboard-endpoint`) | `hydrate_profile_secret_sources` runs inside the worker thread without writing plaintext to disk or `os.environ`; `ConfigBackendUnavailable` still propagates fail-closed. |
| Host auth provider process-home ownership (`openspec/specs/dashboard-auth/spec.md`) | `SelfHostedOIDCProvider` stays bound to `_process_home`; `OIDCSessionStore._read_connection` never rebinds paths. |
| Executor isolation (`#95559`, `test_web_server_executor_isolation.py`) | All offloaded calls use `starlette.concurrency.run_in_threadpool` (AnyIO worker pool), independent of `asyncio`'s default executor. |
| Anti-thundering-herd discipline (`web_read_coalescing.py`, Honcho) | Existing `/api/profiles` `coalesced_read` preserved; extended with event-loop async singleflight for both auth verification and profile scope preparation. |

---

## 6. Architecture Updates

> Target architecture documentation updates to propose during Phase 5 post-archive sync (when `docs/architecture.md` exists in the target repository):

1. **Web Server Request Lifecycle & Event-Loop Isolation**:
   - Document the **Two-Phase Async Profile Scope Pattern** (`async_config_profile_scope` / `async_plugin_request_scope` in `hermes_cli/web_server_profiles.py` and `hermes_cli/web_server_plugin_profiles.py`): Phase 1 prepares `(profile_dir, scoped, secrets)` off the event loop via AnyIO `run_in_threadpool` with event-loop singleflight and generation-guarded TTL caching; Phase 2 binds `HERMES_HOME` and `secret_scope` ContextVars purely in-memory on the event loop and stores a task-local weakref-bound prepared record so nested middleware/dependency entries perform zero I/O.
   - Document **Off-Loop Plugin Consent & Discovery Evaluation** in `hermes_cli/web_server_dashboard.py` and `hermes_cli/web_server_plugin_profiles.py`: `_plugin_api_request_refused`, `in_process_router_refused`, `forward_secondary_plugin_request`, and `refuse_secondary_plugin_socket` evaluate plugin discovery and config consent off-loop with a `config_write_generation`-invalidated enable-sets cache.
   - Document **Zero-Deepcopy Startup Readiness** (`is_startup_ready()` using `load_config_readonly()`).
2. **Dashboard Authentication Off-Loop Verification & Storage Read Path**:
   - Document `verify_access_token_async` (`hermes_cli/dashboard_auth/middleware.py`) and `_ws_auth_reason_async` / `_ws_auth_ok_async` (`hermes_cli/web_server_chat.py`, wired into `_ws_gate` for `/api/console`, `/api/pty`, `/api/host-terminal` as well as `/api/ws`, audio streams, and plugin WebSockets) using AnyIO `run_in_threadpool` with zero-TTL in-flight-only singleflight coalescing keyed by `(id(provider), sha256(token))`.
   - Document `OIDCSessionStore._read_connection` (`plugins/dashboard_auth/self_hosted/sessions.py`) separating read-only verification (zero `mkdir`/`touch`/DDL + cached `tracking_path` for `sqlite_safe_read.connect_tracked`) from write operations (`issue`, `refresh`, `revoke`).
3. **Stale Knowledge Base Documents Flagged for Phase 5 Review**:
   - `workspaces-openspec:openspec/exploration/2026-11-01-hermes-security-protection-exploration` (Layer 1 middleware & request-utils offload notes)
   - `hermes-agent-openspec:openspec/change/active/hermes-security-hardening-p0-p1` (verify middleware contract alignment)
   - `hermes-agent-openspec:openspec/spec/fleet-cloudflare-oidc-dashboard-endpoint` (add read-only `OIDCSessionStore` verify path & zero-TTL singleflight notes)
