# Proposal: Offload Web-Server Event-Loop Blocking (`ISS-06`)

## Why

On `2026-12-06` (`06:16:05` – `14:24:28`), `O:/workspaces/_config/agent4070/hermes/logs/errors.log` recorded **31** `event loop stalled` warnings (`5.3s – 42.9s`), of which **17** occurred in `hermes_cli.web_server` (`5.9s – 42.9s`). Every single one of the **12** application-attributed `hermes_cli.web_server` stall stack traces (`5.9s – 20.0s`) originates from three synchronous filesystem, SQLite, and secret-scope operations executed directly on the asyncio event loop:

1. **Auth Token Verification (`5` stalls, `5.9s – 20.0s`)**: `gated_auth_middleware` (`hermes_cli/dashboard_auth/middleware.py:274,335,397`) and WebSocket token auth (`hermes_cli/web_server_chat.py:327`) invoke `_verify_access_token` → `scan_session_providers` synchronously on the event loop. For `SelfHostedOIDCProvider`, every single `OIDCSessionStore.verify()` (`plugins/dashboard_auth/self_hosted/sessions.py:32-56,104-118`) runs `mkdir`, `touch`, `connect_tracked` (`PRAGMA database_list` + `ntpath.realpath` under `_live_lock`), and 3 DDL statements (`CREATE TABLE/INDEX IF NOT EXISTS`) on every HTTP request.
2. **Profile & Secret Scope Construction (`3` stalls, `6.0s – 8.2s`)**: `_plugin_api_runtime_gate` (`web_server.py:505`), `PluginApiWebSocketGate` / `_plugin_route_secret_scope` (`web_server_dashboard.py:1118,1146,1167,1334`), and async router handlers (`status.py`, `actions.py`, `audio.py`, `cron.py`, `files.py`, `messaging.py`) enter synchronous `_config_profile_scope` (`web_server_profiles.py:222-269`) directly on the event loop, triggering `Path.resolve()` (`ntpath.realpath`), `hydrate_profile_secret_sources` (Vaultwarden/plugin discovery), `load_env_file`, and `load_managed_env` (`Path.stat`) on the loop—and entering it **twice** per `/api/plugins/*` request.
3. **Plugin Consent, Discovery & Startup Config Deepcopy (`4` stalls, `6.0s – 17.9s`)**: `_plugin_api_request_refused` (`web_server_dashboard.py:1079-1083`), `in_process_router_refused` (`web_server_dashboard.py:1170`), `forward_secondary_plugin_request` (`web_server_plugin_profiles.py:264`), and `refuse_secondary_plugin_socket` (`web_server_plugin_profiles.py:296`) call `_get_dashboard_plugins()` (`Path.is_dir` per plugin), `_secondary_hosted_plugin()`, and `_plugin_consent_withheld` → `load_config_readonly` → `_load_config_cache_sig` (6 `is_file`/`stat` calls per request) on the event loop. Additionally, `is_startup_ready()` (`web_server.py:268`) executes `load_config()` (full `copy.deepcopy`) on every pre-ready request.

Because these blocking paths execute on the single asyncio event-loop thread, a single Windows AV/filesystem pause freezes all concurrent HTTP responses, WebSocket heartbeats, and Desktop polls across the dashboard, causing false disconnects and cascading reconnect storms.

## What Changes

1. **Off-Loop Auth Verification & In-Flight Coalescing (`dashboard-auth`)**:
   - Introduce `verify_access_token_async(...)` in `hermes_cli/dashboard_auth/middleware.py` using AnyIO's threadpool (`run_in_threadpool`, isolated from `asyncio`'s default executor per `#95559`) and replace all synchronous `_verify_access_token` calls in `gated_auth_middleware`, `_serve_bearer`, and async WebSocket upgrade auth (`_ws_auth_reason_async`, `_ws_auth_ok_async`, and `async def _ws_gate` for `/api/console`, `/api/pty`, `/api/host-terminal`).
   - Add zero-TTL in-flight-only singleflight coalescing (`verify_singleflight`) keyed by `(id(provider), sha256(token))` so burst requests carrying the same credential collapse into one worker verification with **zero** revocation delay and **zero** stale caching across DB/IdP outages.
   - Refactor `OIDCSessionStore.verify()` (`plugins/dashboard_auth/self_hosted/sessions.py`) to use a dedicated read-only `_read_connection()` that skips `mkdir()`, `touch()`, and DDL statements on steady-state reads and caches canonical `tracking_path` once per store instance to avoid repeated `PRAGMA database_list` + `ntpath.realpath` inside `sqlite_safe_read._live_lock`.
2. **Two-Phase Async Profile & Secret Scope Resolution (`web-server-event-loop-offload`)**:
   - Introduce `async_config_profile_scope` (`hermes_cli/web_server_profiles.py`) and `async_plugin_request_scope` (`hermes_cli/web_server_plugin_profiles.py`) implementing a strict two-phase split: **Phase 1** prepares `(profile_dir, scoped, secrets_copy, generation)` on a worker thread (`run_in_threadpool`) using `hermes_home_key` (eliminating raw `Path.resolve()`), generation-guarded short-TTL caching (internal module constants `_PROFILE_SCOPE_CACHE_TTL_S = 2.0` / `_PROFILE_SCOPE_CACHE_TTL_UNDER_PYTEST = 0.0`, zero new `HERMES_*` env vars per `HX002`), and per-key singleflight coalescing; **Phase 2** binds `HERMES_HOME` and `secret_scope` ContextVars purely in-memory on the event loop and records the prepared scope in a task-local ContextVar so nested/repeated `_config_profile_scope` entries in the same request do zero I/O.
   - Migrate all direct event-loop async middleware, WebSocket gates, plugin route dependencies, and async router handlers (`web_server.py`, `web_server_dashboard.py`, `web_server_plugin_profiles.py`, `web_routers/{status,actions,audio,cron,files,messaging}.py`) to `async_config_profile_scope` / `async_plugin_request_scope`.
   - Wire explicit cache invalidation hooks (`invalidate_profile_scope_cache`) and generation bumps (`env_file_generation`, `config_write_generation`, `secret_source_generation`, `managed_cache_generation`, `multiplex_active`) so in-process writes and fail-closed multi-profile transitions take effect immediately (`0ms` staleness).
3. **Off-Loop Plugin Consent/Discovery & Zero-Deepcopy Startup Readiness (`web-server-event-loop-offload`)**:
   - Move `_get_dashboard_plugins()`, `_plugin_consent_withheld()`, `in_process_router_refused()`, and `_secondary_hosted_plugin()` (in both `forward_secondary_plugin_request` and `refuse_secondary_plugin_socket`) off the event loop in `web_server_dashboard.py` and `web_server_plugin_profiles.py`, backed by a generation-guarded short-TTL cache (`_PLUGIN_CONSENT_CACHE_TTL_S = 2.0` / `_PLUGIN_CONSENT_CACHE_TTL_UNDER_PYTEST = 0.0`) for `_plugin_enable_sets_here()` keyed on `(hermes_home_key, config_write_generation)`.
   - Switch `is_startup_ready()` (`web_server.py:256-276`) from `load_config()` to `load_config_readonly()` (eliminating full `copy.deepcopy` on the event loop while preserving exact HTTP `503` + `Retry-After: 3` behavior).

## Capabilities

### New Capabilities
- `web-server-event-loop-offload`: Non-blocking two-phase async profile/secret-scope resolution, generation-guarded caching and singleflight coalescing, off-loop plugin consent/discovery gating, and zero-deepcopy startup readiness checks across `hermes_cli/web_server*` and `hermes_cli/web_routers/*`.

### Modified Capabilities
- `dashboard-auth`: Off-loop access-token verification with zero-TTL in-flight singleflight coalescing across HTTP middleware and WebSocket upgrades, plus lock-lean read-only session verification in `OIDCSessionStore`.

## Impact & Constraints

- **Files Modified (Phase 2, strictly inside isolated worktree `O:/workspaces/.worktrees/wt-offload-web-server-event-loop-blocking`)**:
  - `hermes_cli/dashboard_auth/middleware.py`, `hermes_cli/dashboard_auth/request_utils.py`, `plugins/dashboard_auth/self_hosted/sessions.py`
  - `hermes_cli/web_server.py`, `hermes_cli/web_server_profiles.py`, `hermes_cli/web_server_plugin_profiles.py`, `hermes_cli/web_server_dashboard.py`, `hermes_cli/web_server_chat.py`, `hermes_cli/env_loader.py`, `hermes_cli/managed_scope.py`
  - `hermes_cli/web_routers/{status,actions,audio,cron,files,messaging,chat_ws}.py`
  - New regression test suites under `tests/hermes_cli/` and `tests/plugins/dashboard_auth/`.
- **Preserved Invariants & Commander Constraints**:
  - `_resolve_session_token()` (`$HERMES_HOME/.dashboard_session_token`, `0600`) remains untouched.
  - `is_startup_ready()` HTTP `503` (`Retry-After: 3`) in `auth_middleware` and `gated_auth_middleware` remains intact.
  - Single-owner/SSO posture, middleware registration order (`RadarIpPolicyMiddleware` pure ASGI HTTP+WS contract, `AuthBodyLimitMiddleware`), host-home auth ownership, and Vaultwarden zero-plaintext memory hydration remain unchanged.
  - Anti-thundering-herd coalescing on `/api/profiles` (`web_read_coalescing.coalesced_read`) is preserved and extended to auth verification and profile scope preparation.
- **Explicit Non-Goals (Out of Scope)**:
  - The `14` `gateway.run` stalls (`windows_events._poll`, `httpcore`/`socket.getaddrinfo`, `buzz/adapter.py` `hermes_subprocess_env`, `run_profile_reconcile.py`) belong to a separate gateway follow-up change.
- **Blast-Radius References**:
  - On-disk authoritative specs: `openspec/specs/dashboard-auth/spec.md`, `openspec/specs/vaultwarden-credential-ladder/spec.md`.
  - KB references (Tier 1 aid): `workspaces-openspec:openspec/exploration/2026-11-01-hermes-security-protection-exploration`, `hermes-agent-openspec:openspec/change/active/hermes-security-hardening-p0-p1`, `hermes-agent-openspec:openspec/spec/fleet-cloudflare-oidc-dashboard-endpoint`.
  - Exploration: `explorations/2026-12-06-offload-web-server-event-loop-blocking-exploration.md`.
