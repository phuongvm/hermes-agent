# Tasks: Fix Honcho LAN JWT Authentication (`fix-honcho-lan-jwt-auth`)

All implementation and test execution MUST run inside isolated §9 worktree `O:/workspaces/.worktrees/wt-honcho-lan-auth` (`fix/honcho-lan-jwt-auth`) with `HERMES_GOVERNANCE_AUDIT_DISABLE=1` and ABI-isolated `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E`.

## 1. Deep Credential-Resolution Seam (`client.py` & `client_cache.py`)

- [x] 1.1 Implement `_looks_like_jwt`, `resolve_effective_base_url`, and `resolve_effective_api_key` in `plugins/memory/honcho/client.py` (strict 3-segment base64url JWT check rejecting `alg: "none"`, `hch-*`, and opaque strings; explicit host/dot-form/root `honcho.json` precedence; explicit empty host `apiKey: ""` opt-out; `useEnvApiKey` / `honcho.use_env_api_key` / `HONCHO_LOCAL_AUTH` opt-in; remote URL fallback) and add unit tests in `tests/honcho_plugin/test_client.py` covering every decision-table row.
  - Proof: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider -q O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/honcho_plugin/test_client.py -k "resolve_effective_api_key or looks_like_jwt or local_base_url or lan_default_host"`
- [x] 1.2 Wire `_build_client()` (`plugins/memory/honcho/client.py`) and `_credential_fingerprint()` (`plugins/memory/honcho/client_cache.py`) through `resolve_effective_base_url` and `resolve_effective_api_key`, and add integration/cache-eviction tests in `tests/honcho_plugin/test_client.py` and `tests/honcho_plugin/test_client_identity_isolation.py` proving LAN JWT forwarding, `HONCHO_LOCAL_AUTH` toggle cache eviction, explicit empty host `apiKey: ""` handling, and OAuth refresh-token slot stability.
  - Proof: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider -q O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/honcho_plugin/test_client.py O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/honcho_plugin/test_client_identity_isolation.py O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/plugins/test_honcho_client_config.py`

## 2. Truthful Non-OAuth & Placeholder Auth Diagnostics (`session_auth.py`)

- [x] 2.1 Implement `_classify_auth_failure()` and `auth_kind`-aware `_record_auth_failure()` / `_auth_error_message()` in `plugins/memory/honcho/session_auth.py`, update `SessionAuthMixin._authed_call()` to skip `_force_reauth()` and emit redacted, truthful diagnostics for `"local_placeholder"` and `"static"` credentials while preserving OAuth refresh + single-retry recovery unchanged, and add tests in `tests/honcho_plugin/test_auth_recovery.py`.
  - Proof: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider -q O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/honcho_plugin/test_auth_recovery.py O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/honcho_plugin/test_oauth.py`

## 3. Honcho CLI Status & Setup Parity (`cli.py`)

- [x] 3.1 Update `plugins/memory/honcho/cli.py` so `cmd_status` uses `_host_block()`, `resolve_effective_base_url()`, and `resolve_effective_api_key()` for truthful masked `Auth:` provenance output, `_show_peer_cards()` re-raises `HonchoAuthError` so `cmd_status` prints `Connection... FAILED` instead of `OK` (keeping non-auth errors fail-open), and `cmd_setup` uses `_is_local_base_url()` across host/root `baseUrl`; add unit tests in `tests/honcho_plugin/test_cli.py`.
  - Proof: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider -q O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/honcho_plugin/test_cli.py`

## 4. Full Honcho Regression & Worktree Hygiene

- [x] 4.1 Run the full Honcho plugin test suite inside `O:/workspaces/.worktrees/wt-honcho-lan-auth` to confirm zero regressions across client, OAuth, auth recovery, identity isolation, CLI, observer topology, and config schema suites.
  - Proof: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -m pytest -p no:cacheprovider -q O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/honcho_plugin O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/plugins/test_honcho_client_config.py O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/plugins/test_honcho_client_concurrency.py O:/workspaces/.worktrees/wt-honcho-lan-auth/tests/plugins/memory/test_honcho_config_schema.py`
- [x] 4.2 Verify worktree diff hygiene (`git diff --check`) and confirm zero edits outside `plugins/memory/honcho/`, `tests/honcho_plugin/`, and `openspec/changes/fix-honcho-lan-jwt-auth/`.
  - Proof: `git --no-pager -C O:/workspaces/.worktrees/wt-honcho-lan-auth diff --check origin/main`

## Workflow follow-up

- Complete Stage 1C independent `@reviewer` proposal review (`reviews/findings-proposal-v1.md`, `Verdict: APPROVED`) and pause at the Commander Approval Gate before Phase 2 `@coder` dispatch.
- After Phase 2 implementation and Phase 3 verification (`findings-verify-v1.md`, `Verdict: APPROVED`), obtain Commander archive approval, sync specs via `openspec_sync_specs`, archive via `openspec_change_archive`, and review Phase 5 stale KB docs (`hermes-agent-openspec:openspec/exploration/2026-10-12-expanded-platform-observability-sentinel`).
