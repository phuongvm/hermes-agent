# Stage 1C Two-Axis Proposal Review: `fix-honcho-lan-jwt-auth` (G-01)

Verdict: APPROVED
Change: fix-honcho-lan-jwt-auth
Track: Track A (`ARCHITECTURE_OPENSPEC_TRACK_A`)
Reviewer: `@reviewer`
Worktree: `O:/workspaces/.worktrees/wt-honcho-lan-auth` (`fix/honcho-lan-jwt-auth`, `HEAD = 99f43244fba91e4ffe39c17bc62d7a7e202de89b`)
Review Round: 1 (Proposal / Spec / Design / Tasks Gate)

---

## Executive Summary

- **Axis 0 (Objective & YAGNI Fit)**: **PASS** — Strictly scoped to resolving G-01 (`401 Invalid JWT` across 7 `agent4070` profiles on `http://192.168.100.110:8008`) with an evidence-backed Option A (Sub-option A1 + A3) vs Option B evaluation. Zero speculative platform engineering and zero live-infra mutations.
- **Axis 1 (Governance, Executability & Stage 1C Security/Ordering Checklist)**: **PASS** — `openspec.cmd validate fix-honcho-lan-jwt-auth --strict --json` and `proof_validator.py --mode enforce --json` both exit `0`; exploration artifact has 100% byte parity with `openspec/workspace/explorations/`; all 4 semantic security/ordering gates pass; worktree is clean outside `openspec/`.
- **Axis 2 (Spec Fidelity vs Real Source Seams & Unit Tests)**: **PASS** — `resolve_effective_api_key`, `_looks_like_jwt`, `_classify_auth_failure`, and `cli.py` parity match live code seams in `client.py`, `client_cache.py`, `session_auth.py`, `oauth.py`, and `cli.py` while preserving `test_local_base_url_without_host_key_uses_placeholder`, explicit empty host `apiKey: ""`, named-profile isolation, and OAuth rotation.
- **Blockers**: `0`
- **Non-Blocking Hardening Notes (Phase 2 `@coder` Advisories)**: `4`

---

## Axis 0: Objective & Simplicity / YAGNI Fit

- **Original Commander Objective**: Resolve G-01 (P0 live `401 Invalid JWT` failure pausing Honcho memory sync and recall across all 7 Hermes profiles on `agent4070` since `2026-12-16 14:05:06`), evaluating Option A vs Option B.
- **Approved Scope Tier**: `ARCHITECTURE_OPENSPEC_TRACK_A`.
- **Evaluation**:
  - `proposal.md` directly evaluates **Option A (Sub-option A1 + A3)** against **Option B** (`AUTH_USE_AUTH=false` on `192.168.100.110:8008`) using verified infrastructure facts (`docker-compose/honcho/docker-compose.yml:17-18` binds `0.0.0.0:8008`, routed publicly via Cloudflare Tunnel `honcho-api.ptdev.vip`, serving multi-workspace tenants). Rejecting Option B is grounded and unambiguous.
  - Design avoids over-engineering: one deep pure-function seam (`resolve_effective_api_key` + `resolve_effective_base_url` + `_looks_like_jwt`) in `plugins/memory/honcho/client.py` shared by all 3 consumers (`_build_client`, `client_cache._credential_fingerprint`, `cli.cmd_status`), one focused `_classify_auth_failure` helper in `plugins/memory/honcho/session_auth.py`, and targeted diagnostic/setup parity in `plugins/memory/honcho/cli.py`.
  - No unrequested sub-specs, no config/Vaultwarden rewrites, and no `docker-compose` edits.

---

## Axis 1: Governance, Executability & Semantic Security/Ordering Checklist

### 1.1 Independent Proof & Parity Verification

1. **OpenSpec Strict Validation**:
   - Command: `C:\nvm4w\nodejs\openspec.cmd validate fix-honcho-lan-jwt-auth --strict --json` (in `O:/workspaces/.worktrees/wt-honcho-lan-auth`)
   - Exit Code: `0`
   - Output: `valid: true`, `issues: []`, `totals: {items: 1, passed: 1, failed: 0}`
2. **Proof Validator (`enforce`)**:
   - Command: `O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E O:/workspaces/.agents/plugins/hermes-governance/core/proof_validator.py --tasks O:/workspaces/.worktrees/wt-honcho-lan-auth/openspec/changes/fix-honcho-lan-jwt-auth/tasks.md --mode enforce --json`
   - Exit Code: `0`
   - Output: `{"ok": true, "mode": "enforce", "tasks_checked": 6, "findings": []}`
3. **Exploration Byte-Parity & `.openspec.yaml` Link**:
   - `.openspec.yaml:3` sets `x-exploration: openspec/workspace/explorations/2026-12-16-fix-honcho-lan-jwt-auth-exploration.md`.
   - Both `openspec/changes/fix-honcho-lan-jwt-auth/explorations/2026-12-16-fix-honcho-lan-jwt-auth-exploration.md` and `openspec/workspace/explorations/2026-12-16-fix-honcho-lan-jwt-auth-exploration.md` are byte-identical (`BYTE_PARITY: True`, `LEN: 23686`, `SHA256: c3b49528077d75d93ab6da1fe2b0e255f25f6e20c14de07252c8e4785859c093`).
4. **Worktree & Primary Repo Cleanliness**:
   - `git -C O:/workspaces/.worktrees/wt-honcho-lan-auth status --short` -> `?? openspec/changes/fix-honcho-lan-jwt-auth/` and `?? openspec/workspace/explorations/2026-12-16-fix-honcho-lan-jwt-auth-exploration.md` only (plus `reviews/findings-proposal-v1.md` created by this review).
   - `git -C O:/workspaces/oss/hermes-agent status --short` -> empty (clean, `HEAD = 99f43244fba91e4ffe39c17bc62d7a7e202de89b`).

### 1.2 Stage 1C 4-Item Semantic Security & Ordering Checklist

1. **Deploy Ordering**: **PASS** — Single-PR merge (`wt-honcho-lan-auth` -> `origin/main`) + gateway restart; zero pre-deploy Vaultwarden, `honcho.json`, `config.yaml`, or Docker `.env` migrations required because Vaultwarden already injects `HERMES_HONCHO_API_KEY`. Rollback is a single `git revert`.
2. **CIDR / Firewall**: **PASS** — Preserves `_is_local_base_url()` boundaries (`plugins/memory/honcho/client.py:248-266`: loopback, RFC1918 private, link-local, ULA, Tailscale CGNAT `100.64.0.0/10`) and keeps `AUTH_USE_AUTH=true` active on `intel_nuc` (`0.0.0.0:8008` / `honcho-api.ptdev.vip`), preventing unauthenticated LAN or public-tunnel exposure.
3. **Least-Priv Sudo**: **PASS** — Zero privileged operations, zero sudo, zero Windows ACL/firewall mutations, zero Vaultwarden writes, and zero remote SSH/Docker changes.
4. **Secret-Free CLI `argv`**: **PASS** — All 6 `Proof:` commands in `tasks.md` invoke `pytest` or `git diff --check` with zero credentials or tokens in CLI arguments; runtime error paths scrub exception strings via `_redact_sensitive_text(..., force=True)` (`plugins/memory/honcho/session_auth.py:10,51,59,144`).

---

## Axis 2: Spec Fidelity vs Real Source Seams & Unit Tests

### 2.1 Source Seam Alignment

1. **Deep Credential Seam (`plugins/memory/honcho/client.py:648-693`, `client_cache.py:40-69, 176-198`)**:
   - Current `client.py:683-685` discards `config.api_key` whenever `_is_local_base_url(base_url)` is `True` and `explicit_key` is falsy.
   - `design.md` Priority 1–7 cleanly resolves:
     - Explicit empty host `"apiKey": ""` (or whitespace) on local URLs -> `("local", "local_placeholder")`, overriding ambient `HONCHO_API_KEY` JWTs and preserving `tests/honcho_plugin/test_client.py:593-629` (`test_lan_default_host_empty_key_uses_local_placeholder`).
     - Non-empty explicit `honcho.json` host/dot-form/root `apiKey` -> `(config.api_key or explicit_key, "honcho_json")`, preserving `test_dot_form_legacy_host_key_keeps_local_api_key` (`test_client.py:366-383`), `test_local_base_url_honors_top_level_api_key` (`test_client.py:411-428`), and `client_cache.py:194` (`_refresh_oauth` mutating `config.api_key` in memory while `config.raw` holds the pre-rotation key).
     - `_is_local_base_url(effective_url)` + `_looks_like_jwt(config.api_key)` -> `(config.api_key, "env_jwt")`, solving G-01 across all 7 `agent4070` profiles without touching `honcho.json`.
     - Cloud/opaque `config.api_key` (`"cloud-root-key"`, `"hch-*"`) without opt-in -> `("local", "local_placeholder")`, preserving `test_local_base_url_without_host_key_uses_placeholder` (`test_client.py:389-405`).
     - Named-profile isolation (`test_named_profile_host_block_does_not_inherit_default_key`, `tests/plugins/test_honcho_client_config.py:148-167`) remains intact because `_connection_fields()` (`client.py:279-285`) does not inherit `hosts.hermes.apiKey`.
   - `client_cache._credential_fingerprint()` (`client_cache.py:40-69`) checks `oauth.refreshToken` before calling `key_fn()`, so routing `key_fn()` through `resolve_effective_api_key` keeps OAuth refresh-token slots stable across access-token rotation (`test_oauth_refresh_token_is_fingerprint_basis`) while evicting stale non-OAuth slots on `HONCHO_LOCAL_AUTH` or `apiKey: ""` toggles.

2. **Non-OAuth / Placeholder Diagnostics (`plugins/memory/honcho/session_auth.py:50-156`, `oauth.py:154-182`)**:
   - `_classify_auth_failure` accurately accounts for in-memory OAuth test fixtures where `raw={}` and `api_key="hch-at-x"` (`tests/honcho_plugin/test_auth_recovery.py:298,421,759,870`), concurrent `_http.api_key="hch-at-old"` rotation tests (`test_auth_recovery.py:380-402`), legacy dot-form host blocks via `_host_block()`, and daemon-thread disk checks via `self._bound_config_path()`.
   - Defaulting `auth_kind: str = "oauth"` on `_auth_error_message` and `_record_auth_failure` preserves source compatibility with 1-arg callers (`test_auth_recovery.py:547`).

3. **CLI Status & Setup Parity (`plugins/memory/honcho/cli.py:846-848, 971-983, 1011-1033`)**:
   - Keeping `_resolve_api_key` (`cli.py:193-215`) untouched avoids breaking `TestResolveApiKey.test_accepts_https_base_url` (`tests/honcho_plugin/test_cli.py:40-45`), while updating `cmd_status` to call `resolve_effective_base_url` + `resolve_effective_api_key` and `_host_block`.
   - Re-raising `HonchoAuthError` in `_show_peer_cards` (`cli.py:1018-1032`) makes `cmd_status` print `Connection... FAILED (...)` instead of `OK`, preserving `TestCmdStatus.test_reports_connection_failure_when_session_setup_fails` (`test_cli.py:117-170`) and fail-open behavior for non-auth errors.
   - Upgrading `cmd_setup` (`cli.py:846-847`) to inspect host-block and root URLs via `_is_local_base_url()` fixes LAN/VPN deployment detection.

---

## Findings Partition

### BLOCKER

- *(None — `0` blockers identified.)*

### NON-BLOCKING HARDENING (Advisory Notes for Phase 2 `@coder`)

1. **[Advisory] `tests/honcho_plugin/test_cli.py:123` (`TestCmdStatus.FakeConfig`) omits `.raw`**:
   - `TestCmdStatus.FakeConfig` defines `enabled`, `api_key`, `workspace_id`, `host`, `base_url`, etc., without a `.raw` attribute. Ensure `resolve_effective_base_url` and `resolve_effective_api_key` read `getattr(config, "raw", None) or {}` and `getattr(config, "host", HOST)` rather than bare `config.raw` so duck-typed test configs do not raise `AttributeError`.
2. **[Advisory] `MagicMock` / non-`str` bearer guard in `_classify_auth_failure` (`plugins/memory/honcho/oauth.py:154-156`)**:
   - `oauth.is_oauth_access_token(value)` calls `value.startswith("hch-at-")`. In `session_auth.py:_classify_auth_failure`, guard `isinstance(token, str)` before calling `oauth.is_oauth_access_token(token)` so mocked `self.honcho._http.api_key` objects in tests never yield a truthy `MagicMock` or `AttributeError`.
3. **[Advisory] `HONCHO_LOCAL_AUTH` fail-closed multiplex behavior (`design.md:59` vs `agent/secret_scope.py:166-192`)**:
   - `get_secret("HONCHO_LOCAL_AUTH", "")` already reads `os.environ` in non-multiplexed processes and only raises `UnscopedSecretError` when multiplexing is active with no bound scope. Prefer catching `UnscopedSecretError` and returning `""` (matching `client.py:83-86` `HERMES_HONCHO_HOST`) instead of falling back to `os.environ` so cross-profile multiplex isolation remains strict.
4. **[Advisory] `cmd_status` connectivity gate when `base_url` comes solely from `config.yaml` (`plugins/memory/honcho/cli.py:1008`)**:
   - `if not (hcfg.enabled and (hcfg.api_key or hcfg.base_url)):` runs before `_show_peer_cards`. Consider checking `effective_url` (from `resolve_effective_base_url`) alongside `hcfg.base_url` so profiles configuring `honcho.base_url` exclusively in `config.yaml` still execute the connectivity check.

---

## Terminal Verdict

`Verdict: APPROVED` — Ready for Commander Approval Gate before Phase 2 `@coder` implementation.
