# Web Server Event Loop Offload Specification

## Requirements

### Requirement: Two-Phase Async Profile and Secret Scope Resolution
Async web-server middleware, plugin gates, and route handlers MUST enter profile and secret scopes through a two-phase async context manager (`async_config_profile_scope` / `async_plugin_request_scope`) that resolves paths via `hermes_home_key`, hydrates external secrets, and builds the secret mapping off the event loop in Phase 1, then binds `HERMES_HOME` and `secret_scope` ContextVars purely in-memory on the event loop in Phase 2.

#### Scenario: Slow secret-source hydration or dotenv read does not stall event-loop heartbeats
- **WHEN** `hydrate_profile_secret_sources`, `build_profile_secret_scope`, or `launch_secret_scope` blocks for `0.5s`
- **AND** an HTTP or WebSocket request enters `async_config_profile_scope` or `async_plugin_request_scope`
- **THEN** concurrent asyncio heartbeat ticks on the event loop MUST continue advancing during Phase 1
- **AND** inside the `async with` body, `get_hermes_home()` and `get_secret()` MUST resolve the target profile's home and secrets

#### Scenario: Bound ContextVars propagate to downstream awaits and worker threads and reset on exit
- **WHEN** a request executes inside `async with async_config_profile_scope("workerb"):` and invokes both an awaited coroutine and `await asyncio.to_thread(get_secret, "PROBE_KEY")`
- **THEN** both MUST observe `workerb`'s secret scope and `HERMES_HOME` override
- **AND** after the `async with` block exits (normally, via exception, or via `asyncio.CancelledError`), both ContextVars MUST be restored in LIFO order with zero leakage into subsequent requests

#### Scenario: Secondary profile requests fail closed and never leak launch credentials
- **WHEN** a request enters `async_config_profile_scope` for a secondary profile home distinct from the process home
- **THEN** `activate_multi_profile_hosting()` MUST be activated before yielding
- **AND** launch-profile secrets MUST NOT appear in the secondary profile's bound secret scope
- **AND** an unknown or invalid profile name MUST raise `HTTPException` (`400` or `404`) before binding any ContextVar

### Requirement: Task-Local Prepared Scope Reuse Across Nested Entries
Once `async_config_profile_scope` or `async_plugin_request_scope` binds a prepared scope for a request task, nested synchronous or async entries for the same profile home and generation within that task SHALL reuse the prepared snapshot in-memory with zero filesystem I/O, while independently spawned tasks and worker threads MUST NOT inherit stale prepared records.

#### Scenario: Plugin runtime gate and plugin route dependency share one off-loop preparation
- **WHEN** an authenticated request hits `/api/plugins/<name>/...` passing through both `_plugin_api_runtime_gate` and `_plugin_route_secret_scope` for the same profile
- **THEN** Phase 1 off-loop secret-scope construction MUST execute at most once for that request task
- **AND** the second entry MUST bind a fresh shallow copy of the task-local prepared scope with zero disk I/O

#### Scenario: Spawned background task does not reuse parent task's prepared record
- **WHEN** a coroutine inside `async_config_profile_scope` spawns an independent `asyncio.create_task(...)`
- **THEN** the spawned task's `prepared_for` lookup MUST miss (weakref task identity mismatch) and resolve afresh rather than pinning the parent request's secrets

### Requirement: Generation-Guarded Profile Scope Cache and Singleflight Coalescing
Profile scope preparation SHALL coalesce concurrent in-flight misses per `(home_key, is_secondary, multiplex_active)` and cache prepared snapshots using bounded internal module TTL constants (`2.0s` default, `0.0s` under `PYTEST_CURRENT_TEST`, zero new `HERMES_*` env vars), invalidating immediately on `.env`, config, secret-source, managed-env, or multi-profile-activation changes and never caching `400`/`404` errors.

#### Scenario: Concurrent profile fan-out coalesces into a single off-loop build
- **WHEN** `10` concurrent requests simultaneously miss the scope cache for the same profile home
- **THEN** `build_profile_secret_scope` / `hydrate_profile_secret_sources` MUST run once for the burst
- **AND** every caller MUST receive an isolated shallow `dict` copy so in-place mutations (`refresh_installed_secret_scope`) never mutate the cached entry or sibling requests

#### Scenario: In-process write or cache reset invalidates cached scope immediately
- **WHEN** a profile scope is cached within its TTL and any of `invalidate_env_file_cache`, `config_backend` write, `reset_secret_source_cache`, `invalidate_managed_cache`, `activate_multi_profile_hosting`, or `invalidate_profile_scope_cache` runs
- **THEN** the very next scope entry MUST bypass the invalidated entry and rebuild off-loop
- **AND** any in-flight worker started under an older generation MUST discard cache publication on completion (`no-stale-overwrite`)

#### Scenario: Failed or unknown profile lookup is never cached
- **WHEN** a request specifies an unknown profile name (`404`) or invalid name (`400`)
- **THEN** the error MUST propagate without populating the scope cache
- **AND** if that profile is created immediately afterward, the next request MUST succeed

### Requirement: Off-Loop Plugin Consent and Discovery Evaluation
Runtime plugin API gates (`_plugin_api_request_refused`, `in_process_router_refused`, `forward_secondary_plugin_request`, `refuse_secondary_plugin_socket`, and `PluginApiWebSocketGate`) SHALL execute plugin discovery and consent checks off the event loop with request ContextVars preserved, backed by a config-generation-invalidated enable-sets cache (`2.0s` internal TTL, `0.0s` under pytest, zero new `HERMES_*` env vars) that fails closed on unreadable config.

#### Scenario: Slow config stat or plugin directory scan does not block event loop
- **WHEN** `load_config_readonly` or `_get_dashboard_plugins` blocks for `0.5s`
- **AND** HTTP or WebSocket requests hit `/api/plugins/<name>/...`
- **THEN** `_plugin_api_request_refused` and `PluginApiWebSocketGate` MUST offload discovery and consent evaluation off the event loop
- **AND** concurrent asyncio heartbeat ticks MUST continue advancing

#### Scenario: Config write immediately invalidates cached plugin enable sets
- **WHEN** a plugin's enable/disable state is cached for a profile and `config_write_generation()` advances after toggling `plugins.enabled` or `plugins.disabled`
- **THEN** the next `/api/plugins/<name>/...` request MUST immediately reflect the updated consent decision (allowing newly enabled plugins and returning 404 / WS 1008 for newly disabled plugins)

#### Scenario: Unreadable config fails closed for user plugins
- **WHEN** `load_config_readonly()` raises an exception while evaluating plugin consent
- **THEN** `_plugin_enable_sets_here()` MUST return `(set(), set())` (empty consent) and MUST NOT cache the error state, refusing user plugins fail-closed

### Requirement: Zero-Deepcopy Startup Readiness Check
`is_startup_ready()` SHALL read `dashboard.startup_grace_seconds` through `load_config_readonly()` without deep-copying the full configuration dictionary on the event loop, while preserving HTTP 503 (`Retry-After: 3`) responses during the startup window and preserving `_resolve_session_token()` persistence semantics.

#### Scenario: Startup grace check avoids load_config deepcopy
- **WHEN** `_startup_ready` is `False` and requests arrive during the startup grace window
- **THEN** `is_startup_ready()` MUST read `dashboard.startup_grace_seconds` via `load_config_readonly()` (zero `copy.deepcopy` of the config tree)
- **AND** `auth_middleware` and `gated_auth_middleware` MUST continue returning HTTP 503 with header `Retry-After: 3` and `error: "server_initializing"`

### Requirement: Executor Isolation Under Default ThreadPool Starvation
Off-loop auth token verification, async profile-scope preparation, and plugin consent evaluation SHALL dispatch through an executor isolated from `asyncio`'s default threadpool so authenticated control-plane and plugin routes remain responsive when the default executor is wedged.

#### Scenario: Authenticated gated request succeeds while asyncio default executor is wedged
- **WHEN** `loop.set_default_executor(ThreadPoolExecutor(max_workers=1))` has its single worker permanently blocked
- **AND** an authenticated request arrives requiring auth token verification, async profile-scope preparation, and plugin consent evaluation
- **THEN** the request MUST complete within `2.0s` without queueing behind the wedged default executor
