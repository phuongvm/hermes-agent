# Stage 1C Proposal Review (v1): `offload-web-server-event-loop-blocking`

Verdict: CHANGES_REQUESTED

- **Target Change**: `O:/workspaces/oss/hermes-agent/openspec/changes/offload-web-server-event-loop-blocking/`
- **Authoritative Sources Checked**:
  - `O:/workspaces/oss/hermes-agent/AGENTS.md`
  - `O:/workspaces/oss/hermes-agent/scripts/code_health/config.py` & `scripts/code_health/py_rules.py`
  - `O:/workspaces/oss/hermes-agent/openspec/specs/dashboard-auth/spec.md`
  - `O:/workspaces/oss/hermes-agent/openspec/specs/vaultwarden-credential-ladder/spec.md`
  - Live source under `hermes_cli/web_server*.py`, `hermes_cli/web_routers/*.py`, `hermes_cli/dashboard_auth/*.py`, `hermes_cli/env_loader.py`, `hermes_cli/managed_scope.py`, `plugins/dashboard_auth/self_hosted/sessions.py`

---

## Independent Validation Gate Outputs

1. `openspec.cmd validate offload-web-server-event-loop-blocking --strict --json` (cwd `O:/workspaces/oss/hermes-agent`) -> **exit 0**:
   - `id="offload-web-server-event-loop-blocking"`, `valid=true`, `issues=[]`, `passed=1`, `failed=0`.
2. `proof_validator.py --tasks O:/workspaces/oss/hermes-agent/openspec/changes/offload-web-server-event-loop-blocking/tasks.md --mode enforce --json` -> **exit 0**:
   - `ok=true`, `mode="enforce"`, `tasks_checked=10`, `findings=[]`.

---

## Stage 1C Semantic Security & Ordering Checklist

1. **Hook / Boot Order**: **PASS** — Middleware registration order in `hermes_cli/web_server.py` (`ChatFileUploadLimitMiddleware`, `PluginApiWebSocketGate`, `_plugin_api_runtime_gate`, `_dashboard_auth_gate`, `auth_middleware`, `_token_auth_seam`, `_dashboard_health_middleware`, `host_header_middleware`) is preserved unchanged; `_plugin_api_runtime_gate` stays after auth (401 before 404 anti-oracle); `is_startup_ready()` preserves HTTP 503 (`Retry-After: 3`); `_resolve_session_token()` is untouched.
2. **CIDR / Default Switch**: **PASS** — `RadarIpPolicyMiddleware`, `host_header_middleware`, `web_server_boundary.py`, and `is_loopback_process_token` are untouched; secondary-profile `activate_multi_profile_hosting()`, `multiplex_active` cache-key partitioning, and fail-closed plugin consent (`load_config_readonly` error -> empty `(set(), set())`) remain intact.
3. **Least-Privilege Permissions**: **PASS** — `OIDCSessionStore._read_connection()` removes `mkdir`/`touch`/DDL on steady-state verification reads while preserving write-path `_connection()` (`0o700` parent, `0o600` DB file).
4. **Secret-Free CLI Argv / Logs / Caches**: **PASS** — `verify_singleflight` keys by `(id(provider), sha256(token).digest())` (no raw token keys or logs); `_PROFILE_SCOPE_CACHE` returns shallow `dict` copies per caller; `weakref.ref(task)` prevents cross-task secret retention; Vaultwarden hydration remains off-disk/off-env in memory.

---

## Axis 1: Standards, Governance, Concurrency & Executability

1. **[HIGH] Blocking `HX002` violation — specs/design/tasks introduce new `HERMES_*` env vars for non-secret config**
   - **Locations**:
     - `specs/web-server-event-loop-offload/spec.md:36` (`HERMES_PROFILE_SCOPE_CACHE_TTL_S`)
     - `design.md:103,128` (`HERMES_PROFILE_SCOPE_CACHE_TTL_S`, `HERMES_PLUGIN_CONSENT_CACHE_TTL_S`)
     - `tasks.md:27,38` (`HERMES_PROFILE_SCOPE_CACHE_TTL_S`, `HERMES_PLUGIN_CONSENT_CACHE_TTL_S`)
   - **Evidence**: `O:/workspaces/oss/hermes-agent/AGENTS.md:43-44` explicitly rejects *"new `HERMES_*` env vars for non-secret config (`.env` is secrets only, behaviour goes in `config.yaml`)"*, and `scripts/code_health/config.py:115-117` + `scripts/code_health/py_rules.py:310-316` enforce **blocking** AST rule `HX002` against `hermes_cli/web_server_profiles.py` and `hermes_cli/web_server_dashboard.py`. Neither variable exists in `origin/main`, so implementing them will fail `scripts/check --only health` (`HX002`) in Phase 2.
   - **Required Fix**: Remove both `HERMES_*` env vars from `proposal.md` (if referenced), `specs/web-server-event-loop-offload/spec.md`, `design.md`, and `tasks.md`. Use internal module TTL constants (e.g. `_PROFILE_SCOPE_CACHE_TTL_S = 2.0`, `_PLUGIN_CONSENT_CACHE_TTL_S = 2.0`, effective TTL `0.0` when `"PYTEST_CURRENT_TEST" in os.environ` unless `monkeypatch`ed in TTL tests) — or, if operator configurability is required, place keys under `dashboard:` in `hermes_cli/config_defaults.py` with docs parity (`tests/ci/test_docs_drift.py`).

2. **[HIGH] `web_routers/oauth.py:433` migration instruction breaks `/api/oauth/nous/start` (`TypeError`)**
   - **Locations**: `explorations/2026-12-06-offload-web-server-event-loop-blocking-exploration.md:56`, `design.md:150`, `tasks.md:30`
   - **Evidence**: Live `hermes_cli/web_routers/oauth.py:425-436` passes `scope=lambda: _config_profile_scope(_oauth_profile_name(profile))` into synchronous generator `anon_auth.run_sign_in(...)`, which is already executed off-loop via `await _httpx_call(lambda _client: next(gen))` (`asyncio.to_thread` at `oauth.py:104-114`). `anon_auth.run_sign_in` enters `with scope():` synchronously inside that worker thread; replacing `_config_profile_scope` with `async_config_profile_scope` (`@asynccontextmanager`) will raise `TypeError` (`_AsyncGeneratorContextManager` is not a sync context manager).
   - **Required Fix**: Remove `hermes_cli/web_routers/oauth.py:433` from the async migration targets in `exploration.md`, `design.md`, and `tasks.md` (and note `hermes_cli/web_server_oauth.py:545` in `exploration.md:57` is likewise a synchronous background poller thread `_profile_device_poller`, not an `async def` event-loop caller).

3. **[LOW] Minor Task 3.3 naming mismatch & Task 5.1 proof completeness**
   - **Locations**: `tasks.md:30` (`_native_ws_scope` vs `design.md:125` `_async_native_ws_scope`); `tasks.md:43-44` (Task 5.1 description names AST audit + `ruff` + `scripts/check --only health`, while `Proof:` omits the AST audit and full `ruff` command).
   - **Required Fix**: Align `tasks.md:30` to `_async_native_ws_scope` and include the AST audit / `ruff check` invocation in Task 5.1 `Proof:`.

- **Axis 1 Summary**: 3 findings (2 HIGH, 1 LOW); worst issue: `HX002` blocking new `HERMES_*` env vars (`HERMES_PROFILE_SCOPE_CACHE_TTL_S` / `HERMES_PLUGIN_CONSENT_CACHE_TTL_S`).

---

## Axis 2: Spec Fidelity & Coverage Completeness

1. **[HIGH] Two live `async def` event-loop blocking call sites missed in exploration, design, and tasks**
   - **Evidence** (verified via AST scan of `hermes_cli/web_server*.py`, `hermes_cli/web_routers/*.py`, `hermes_cli/dashboard_auth/*.py`):
     1. `hermes_cli/web_server_chat.py:468` (`async def _ws_gate` -> `_ws_auth_reason(ws, socket=kind)`): `_ws_gate` is the pre-accept auth gate for `/api/console`, `/api/pty`, and `/api/host-terminal` in `web_routers/chat_ws.py`, and `_ws_auth_reason` invokes synchronous `_verify_access_token` (`web_server_chat.py:327`) in gated mode. Offloading only `_ws_auth_ok` leaves `/api/console`, `/api/pty`, and `/api/host-terminal` WebSocket upgrades blocking the event loop.
     2. `hermes_cli/web_server_plugin_profiles.py:296` (`async def refuse_secondary_plugin_socket` -> `_secondary_hosted_plugin(name)`): calls synchronous `_secondary_hosted_plugin` (which runs `profile_dashboard_plugins` / disk discovery) directly on the event loop right before `_ws_auth_ok(socket)` at line 300.
   - **Required Fix**: Add `_ws_auth_reason_async` (used by both `_ws_auth_ok_async` and `async def _ws_gate`) and offload `_secondary_hosted_plugin` via `run_in_threadpool` in `refuse_secondary_plugin_socket` across `exploration.md`, `design.md`, and `tasks.md`.

2. **[LOW] `OIDCSessionStore.verify()` empty-DB (`"no such table"`) contract discrepancy between `design.md` and delta spec**
   - **Locations**: `design.md:139` vs `specs/dashboard-auth/spec.md:57-63`
   - **Evidence**: `design.md:139` specifies that `sqlite3.OperationalError` containing `"no such table"` (an empty 0-byte DB file created externally) returns `None` cleanly rather than raising `ProviderError`, whereas `specs/dashboard-auth/spec.md:61-63` states unconditionally that `sqlite3.OperationalError` during `verify()` MUST raise `ProviderError` (and lines 57-59 cover only missing file).
   - **Required Fix**: Align `specs/dashboard-auth/spec.md:57-63` so an uninitialized/empty DB (`no such table`) returns `None` while lock/I/O/corruption errors raise `ProviderError`.

- **Axis 2 Summary**: 2 findings (1 HIGH, 1 LOW); worst issue: missed async event-loop blocking sites `web_server_chat.py:468` (`_ws_gate`) and `web_server_plugin_profiles.py:296` (`refuse_secondary_plugin_socket`).
