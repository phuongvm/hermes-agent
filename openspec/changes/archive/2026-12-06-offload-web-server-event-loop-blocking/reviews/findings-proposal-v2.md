# Stage 1C Proposal Review (v2): `offload-web-server-event-loop-blocking`

Verdict: APPROVED

- **Target Change**: `O:/workspaces/oss/hermes-agent/openspec/changes/offload-web-server-event-loop-blocking/`
- **Prior Review**: `reviews/findings-proposal-v1.md` (all 5 findings — 3 HIGH, 2 LOW — verified resolved)

---

## Independent Validation Gate Outputs

1. `C:\nvm4w\nodejs\openspec.cmd validate offload-web-server-event-loop-blocking --strict --json` (cwd `O:/workspaces/oss/hermes-agent`) -> **exit 0**:
   - `valid=true`, `issues=[]`, `passed=1`, `failed=0`.
2. `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E O:/workspaces/.agents/plugins/hermes-governance/core/proof_validator.py --tasks O:/workspaces/oss/hermes-agent/openspec/changes/offload-web-server-event-loop-blocking/tasks.md --mode enforce --json` -> **exit 0**:
   - `ok=true`, `mode="enforce"`, `tasks_checked=10`, `findings=[]`.
3. Residual `HX002` env-var check (`HERMES_PROFILE_SCOPE_CACHE_TTL_S` / `HERMES_PLUGIN_CONSENT_CACHE_TTL_S` across non-review change artifacts): **0 matches**.

---

## Stage 1C Semantic Security & Ordering Checklist

1. **Hook / Boot Order**: **PASS** — Middleware registration order in `hermes_cli/web_server.py` preserved; `_plugin_api_runtime_gate` stays after auth (401 before 404 anti-oracle); `is_startup_ready()` preserves HTTP 503 (`Retry-After: 3`); `_resolve_session_token()` untouched.
2. **CIDR / Default Switch**: **PASS** — `RadarIpPolicyMiddleware`, `host_header_middleware`, `web_server_boundary.py`, and `is_loopback_process_token` untouched; `activate_multi_profile_hosting()`, `multiplex_active` cache-key partitioning, and fail-closed `load_config_readonly` empty consent preserved.
3. **Least-Privilege Permissions**: **PASS** — `OIDCSessionStore._read_connection()` skips `mkdir`/`touch`/DDL on steady-state reads while `_connection()` keeps `0o700`/`0o600` write permissions.
4. **Secret-Free CLI Argv / Logs / Caches**: **PASS** — `verify_singleflight` keys by `(id(provider), sha256(token).digest())`; `_PROFILE_SCOPE_CACHE` returns isolated shallow `dict` copies; `weakref.ref(task)` prevents cross-task secret retention; Vaultwarden hydration stays off-disk/off-env in memory.

---

## Axis 1: Standards, Governance, Concurrency & Executability

**PASS (0 findings)**.
- `HX002` compliance verified (`0` new `HERMES_*` env vars; internal module TTL constants `_PROFILE_SCOPE_CACHE_TTL_S` / `_PROFILE_SCOPE_CACHE_TTL_UNDER_PYTEST` and `_PLUGIN_CONSENT_CACHE_TTL_S` / `_PLUGIN_CONSENT_CACHE_TTL_UNDER_PYTEST`).
- Sync off-loop callers (`web_routers/oauth.py:433` inside `anon_auth.run_sign_in` / `_httpx_call`, `web_server_oauth.py:545` `_profile_device_poller`) deliberately retained on synchronous `_config_profile_scope`.
- `design.md` ContextVar two-phase prepare/bind LIFO invariants, AnyIO `run_in_threadpool` executor isolation (`#95559`), event-loop `asyncio.shield` singleflight, and `no-stale-overwrite` generation guards are sound.
- `tasks.md` Task 3.3 aligned to `_async_native_ws_scope`; Task 5.1 includes permanent AST guard `test_no_blocking_calls_in_async_web_handlers`, `ruff check --config ruff.toml`, `scripts/check --only health`, and `git diff --check origin/main`.

## Axis 2: Spec Fidelity & Coverage Completeness

**PASS (0 findings)**.
- All 3 empirical `hermes_cli.web_server` stall clusters (`12/12` app-attributed stalls; `14` `gateway.run` stalls transparently excluded) and every live `async def` event-loop blocking call site — including `web_server_chat.py:468` (`_ws_gate` -> `_ws_auth_reason_async`) and `web_server_plugin_profiles.py:296` (`refuse_secondary_plugin_socket` -> `_secondary_hosted_plugin` + `_ws_auth_ok_async`) — are covered end-to-end across exploration, proposal, delta specs, design (`## Architecture Updates` included), and tasks.
- `specs/dashboard-auth/spec.md:57-63` aligns empty/uninitialized SQLite DB (`"no such table"` -> `None`) vs lock/corruption/I/O (`ProviderError`) with `design.md:140`.
