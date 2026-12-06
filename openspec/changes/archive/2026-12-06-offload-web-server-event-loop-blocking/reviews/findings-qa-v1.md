# QA Process Compliance & E2E Verification Audit (v1): `offload-web-server-event-loop-blocking` (ISS-06) + companion ISS-26

Verdict: APPROVED

- **Track A**: `feat/offload-web-server-event-loop-blocking` @ `b58082280b9dd98a5f8b0814cf98c868313f1b82` (base `260807a6e2`), worktree `O:/workspaces/.worktrees/wt-offload-web-server-event-loop-blocking`
- **Track B**: `fix/iss26-api-server-requested-provider` @ `f9fff50bc1ab4bd5186f9319f552bbbd004f2fd0` (base `260807a6e2`), worktree `O:/workspaces/.worktrees/wt-fix-iss26-openrouter-leak`
- **Auditor**: qa (read-only; only this file written). No MCP tools used.

Counts: **CRITICAL 0 | WARNING 1 | INFO 3**

---

## Findings

### CRITICAL
None.

### WARNING
- **W1 — Pre-existing upstream regression remains open (out of ISS-06 scope per #24).** `tests/plugins/dashboard_auth/test_oidc_application_sessions.py::test_native_http_refresh_ws_ticket_and_logout_after_id_token_expiry` (line ~158, `401 == 200`) fails on clean `260807a6e2` because upstream `refresh_reuse_detection` (`91ee9b1407`) conflicts with fork `SelfHostedOIDCProvider` non-rotating RTs. It is deselected in the ISS-06 proof. Not caused by ISS-06. It needs a separate upstream-sync fix (`plugins/dashboard_auth/self_hosted/__init__.py`: `refresh_reuse_detection -> self._session_store is None`) before any "full suite green" claim.

### INFO
- **I1 — Archive gate not yet satisfied: `unsynced_specs`.** `evaluate_change_gate(..., "archive")` returns `allowed: false, missing: ["unsynced_specs"]`. This is expected before the archive workflow. Delta specs (`specs/dashboard-auth`, `specs/web-server-event-loop-offload`) must be synced via `openspec-sync-specs` / the sanctioned archive path (raw `openspec archive` is blocked).
- **I2 — Non-failing `PytestUnhandledThreadExceptionWarning` in the ISS-06 run.** It comes from a `hermes_logging` rotating-handler `_monitor` thread (`os.stat(agent.log)`), tripped by `tests/home_io_guard.py` ("real hermes home" guard). It was raised during `test_dashboard_auth_verify_offloop.py::test_bearer_cookie_and_plugin_query_verify_run_off_event_loop`. All tests pass (exit 0). It is likely a harness artifact of the externally-set `HERMES_HOME` under `%TEMP%`. Follow-up only, not blocking.
- **I3 — Trivial forwarding wrapper nit.** `web_server_profiles._effective_profile_scope_scope_ttl()` -> `_effective_profile_scope_cache_ttl_s()`, already noted in `findings-verify-v1.md`.

---

## M7 Verification

### 1. OpenSpec traceability (ISS-06) — PASS
| Check | Evidence |
|---|---|
| 1A Exploration | `explorations/2026-12-06-offload-web-server-event-loop-blocking-exploration.md` (26156 B) present |
| 1B 4 artifacts | `proposal.md` (9318 B), `design.md` (27374 B), `tasks.md` (14117 B), `specs/{dashboard-auth,web-server-event-loop-offload}/spec.md` present |
| 1C Proposal review | `reviews/findings-proposal-v2.md` header `Verdict: APPROVED` (v1 findings resolved) |
| Tasks | `tasks.md`: **10/10 `[x]`** (1.1, 2.1-2.3, 3.1-3.3, 4.1-4.2, 5.1) |
| Phase 3 review | `reviews/findings-verify-v1.md` header `Verdict: APPROVED` |
| Strict validate | `C:\nvm4w\nodejs\openspec.cmd validate offload-web-server-event-loop-blocking --strict --json` -> exit 0, `valid:true, issues:[], passed:1, failed:0` |
| Phase gate | `.agents/plugins/hermes-governance/core/artifacts_index.py::evaluate_change_gate(..., "verify_close")` -> **`allowed: true`, `missing: []`**. (`archive` gate: see I1) |

### 2. Role boundary & §9 isolation — PASS
- Primary `O:/workspaces/oss/hermes-agent`: branch `main`, HEAD `260807a6e2d4...`, `git status --short` = only `?? openspec/changes/offload-web-server-event-loop-blocking/`. **0 source edits.**
- Worktree HEADs match the claimed SHAs (`b58082280b...`, `f9fff50bc1...`). Both worktrees have empty `git status --short`.
- File-set overlap ISS-26 (3 files) vs ISS-06 (21 files): **0 files**.
- `git diff --check 260807a6e2 <sha>`: exit 0 on both.

### 3. Independent L4 E2E proof — PASS
Env: `HERMES_GOVERNANCE_AUDIT_DISABLE=1`, fresh temp `HERMES_HOME`/`TEMP`/`TMP`, `HERMES_MANAGED_DIR` unset, `.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider`.

- **ISS-06 worktree**: 4 new files (`test_oidc_session_read_path.py`, `test_dashboard_auth_verify_offloop.py`, `test_web_server_profile_scope_offloop.py`, `test_web_server_plugin_consent_offloop.py`) + `test_web_server_executor_isolation.py` + `test_dashboard_auth_middleware.py` + `test_web_server_plugin_secret_scope.py` -> **`66 passed, 1 warning in 12.53s`** (exit 0). Confirms the repaired `dotenv` env (`test_web_server_plugin_secret_scope.py` passes).
- **AST guard**, run separately: `test_web_server_profile_scope_offloop.py::test_no_blocking_calls_in_async_web_handlers` -> **PASSED** (`1 passed, 6 deselected`).
- **ISS-26 worktree**: `tests/gateway/test_api_selected_provider_auth.py -v` -> **`17 passed, 1 warning in 13.30s`** (exit 0). It includes `test_session_chat_http_e2e_turn2_preserves_ai_router_against_openrouter_env` PASSED (2-turn HTTP E2E), all 4 `never_leaks_to_openrouter_across_turns[...]` variants, `test_prepare_api_runtime_preserves_named_custom_provider_on_turn2`, stale `requested_provider` clear, and lock parity. The only warning is an aiohttp `NotAppKeyWarning` in a pre-existing test helper.

### 4. Merge / archive readiness
- **ISS-06 and ISS-26: ready to merge** (no push performed by QA; branches are independent with 0 file overlap, so merge order is free).
- **Archive**: after merge, run the sanctioned sync of delta specs (I1), then archive via the governed path.
- **Surface to Commander**: W1 (separate upstream-sync fix).
