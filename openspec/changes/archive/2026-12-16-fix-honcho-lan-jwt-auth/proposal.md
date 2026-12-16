# Proposal: Fix Honcho LAN JWT Authentication (`fix-honcho-lan-jwt-auth`)

- **Change Slug**: `fix-honcho-lan-jwt-auth`
- **Track & Scope Tier**: Track A (`ARCHITECTURE_OPENSPEC_TRACK_A`) — Security & Authentication Seam
- **Target Repository / Worktree**: `oss/hermes-agent` (`O:/workspaces/.worktrees/wt-honcho-lan-auth`, branch `fix/honcho-lan-jwt-auth`)
- **Exploration Baseline**: `openspec/changes/fix-honcho-lan-jwt-auth/explorations/2026-12-16-fix-honcho-lan-jwt-auth-exploration.md` (byte-identical canonical copy at `openspec/workspace/explorations/2026-12-16-fix-honcho-lan-jwt-auth-exploration.md`)

## Why

Since `2026-12-16 14:05:06` (Incident **G-01**), Honcho memory sync and recall have been paused with `401 Invalid JWT` across all 7 `agent4070` profiles (`365` hits in `agent.log`, `391` hits in `errors.log`), even though Vaultwarden already injects a valid workspace-scoped HS256 JWT (`HONCHO_API_KEY` -> `vw://notes/HERMES_HONCHO_API_KEY`, verified byte-identical to the actively authenticating `HONCHO_MCP_TOKEN` for workspace `hermes_agent4070`).

Stage 1A empirical reproduction (`0.836s` Tight Red Loop) proved the mechanical root cause in `plugins/memory/honcho/client.py:683-685`: when `_build_client()` detects a local/LAN/VPN address (`_is_local_base_url("http://192.168.100.110:8008") == True`) and finds no plaintext `apiKey` inside `honcho.json`, it silently discards `config.api_key` and substitutes the literal placeholder `"local"`. Switching `_config/agent4070/hermes/honcho.json` from `https://honcho-api.ptdev.vip` (DNS hostname, `_is_local_base_url == False`) to `http://192.168.100.110:8008` (RFC1918 IP, `True`) on `2026-12-15 17:44:34`, followed by the gateway restart at `13:59:08`, triggered `401 Invalid JWT` on the very first Honcho call at `14:05:06,052`.

Two diagnostic defects compounded the incident:
1. `plugins/memory/honcho/session_auth.py:50-63, 143-147` unconditionally calls `_force_reauth(failed_access_token="local")` on any `401` and logs a misleading OAuth `"forcing token refresh ... token refresh did not recover"` failure when no OAuth grant exists.
2. `plugins/memory/honcho/cli.py:193-215, 847, 982, 1011-1032` diverges from `client.py`: `cmd_status` displays `hcfg.api_key` as if it were active while `"local"` is sent, `_show_peer_cards()` swallows `HonchoAuthError` so `cmd_status` prints `Connection... OK` after `401`, and `cmd_setup` hardcodes loopback strings instead of `_is_local_base_url()`.

## Commander Gate: Option A (Recommended) vs Option B

| Evaluation Dimension | **Option A (Sub-option A1 + A3) — RECOMMENDED**: Preserve Auth + Deep Credential Seam | **Option B — REJECTED**: Disable `AUTH_USE_AUTH` on `192.168.100.110:8008` |
|---|---|---|
| **Public Internet Blast Radius** | **Zero** — `honcho-api.ptdev.vip` retains HS256 `HTTPBearer` enforcement. | **CRITICAL** — `docker-compose/honcho/docker-compose.yml:17-18` binds `0.0.0.0:8008`, exposed via Cloudflare Tunnel `honcho-api.ptdev.vip`; disabling auth exposes all workspaces, transcripts, and peer cards publicly. |
| **LAN & Multi-Workspace Isolation** | **Preserved** — workspace-scoped JWTs (`{"w": "hermes_agent4070"}`) keep `hermes_agent4070` isolated from `hermes_asus_vb` and other LAN tenants. | **Destroyed** — any host on `192.168.100.0/24` gains unauthenticated read/write/delete across all workspaces. |
| **Vaultwarden Zero-Plaintext Policy** | **100% Compliant** — `HONCHO_API_KEY` stays in Vaultwarden (`config.yaml`); zero plaintext keys written to `honcho.json`. | **Non-compliant / Regressive** — removes authentication instead of honoring Vaultwarden-injected secrets. |
| **Secret Rotation / Infra Churn** | **Zero** — existing `HERMES_HONCHO_API_KEY` already authenticates (`200 OK` parity with `HONCHO_MCP_TOKEN`). | Requires mutating `intel_nuc` `docker-compose/honcho/.env`, container restarts, and Cloudflare tunnel teardown/re-gating. |
| **Upstream Test Compatibility** | **100% Preserved** — A1 restricts automatic local-URL env forwarding to structurally valid 3-segment JWTs (+ explicit opt-in), keeping `test_local_base_url_without_host_key_uses_placeholder` green and preventing plaintext-HTTP leakage of cloud `hch-*` keys. | Does not fix `client.py:685`, `session_auth.py`, or `cli.py` for any authenticated LAN/VPN self-host. |

**Recommendation for Commander Approval**: Approve **Option A (Sub-option A1 + A3)** and explicitly reject Option B.

## What Changes

- **Deep Credential-Resolution Seam (`plugins/memory/honcho/client.py`, `client_cache.py`)**:
  - Introduce `resolve_effective_api_key(config, base_url=None, *, honcho_cfg=None) -> tuple[str | None, str]` and `_looks_like_jwt(value) -> bool` as the single authoritative seam for effective bearer selection and provenance classification (`honcho_json`, `env_jwt`, `env_opt_in`, `local_placeholder`, `env`, `none`).
  - On `_is_local_base_url(base_url)` without a non-empty `honcho.json` `apiKey`:
    - Respect an explicit empty host-block `"apiKey": ""` as an explicit no-auth opt-out (`"local"`).
    - Honor `config.api_key` automatically when it is a structurally valid 3-segment JWT (base64url JSON header with non-empty `alg != "none"` and JSON object payload, rejecting `hch-*` and opaque strings).
    - Honor non-JWT `config.api_key` only on explicit opt-in (`honcho.json` `useEnvApiKey: true`, `config.yaml` `honcho.use_env_api_key: true`, or `HONCHO_LOCAL_AUTH=1|true|yes|on`).
    - Otherwise fall back to `"local"` (preserving upstream `test_local_base_url_without_host_key_uses_placeholder` and preventing accidental plaintext leakage of cloud `hch-*` credentials).
  - Wire `_build_client()` and `client_cache._credential_fingerprint()` through this seam.
- **Truthful Non-OAuth & Placeholder Auth Diagnostics (`plugins/memory/honcho/session_auth.py`)**:
  - Distinguish placeholder `"local"`, static/JWT non-OAuth credentials, and OAuth-backed sessions in `SessionAuthMixin._authed_call()`, `_record_auth_failure()`, and `_auth_error_message()`.
  - Skip `_force_reauth()` and OAuth refresh logging when `failed_token == "local"` or when no OAuth grant backs the session; emit actionable redacted remediation naming `HONCHO_API_KEY` / `honcho.json` `apiKey`.
  - Preserve existing OAuth forced-refresh and single-retry recovery unchanged whenever an OAuth access token (`hch-at-*`) or host-block OAuth grant is active.
- **CLI Status & Setup Parity (`plugins/memory/honcho/cli.py`)**:
  - Update `cmd_status` to display the effective credential source from `resolve_effective_api_key()` (and resolve legacy dot-form host blocks via `_host_block()`).
  - Propagate `HonchoAuthError` out of `_show_peer_cards()` so `cmd_status` prints `Connection... FAILED (<detail>)` instead of false-positive `OK`.
  - Update `cmd_setup` deployment auto-detection (`cli.py:847`) to use `_is_local_base_url()` across host and root `baseUrl` fields instead of hardcoded loopback strings.

## Capabilities

### New Capabilities
- `honcho-lan-jwt-auth`: Authenticated local/LAN/VPN self-hosted Honcho JWT credential resolution with cloud-key leak protection, truthful non-OAuth/placeholder 401 diagnostics, and CLI status/setup parity.

### Modified Capabilities
- *(None — no existing capability under `oss/hermes-agent/openspec/specs/` specifies Honcho plugin local-URL bearer resolution or `SessionAuthMixin` diagnostics.)*

## Impact

- **Affected Production Modules (`oss/hermes-agent`)**:
  - `plugins/memory/honcho/client.py`
  - `plugins/memory/honcho/client_cache.py`
  - `plugins/memory/honcho/session_auth.py`
  - `plugins/memory/honcho/cli.py`
- **Affected Test Suites (`oss/hermes-agent`)**:
  - `tests/honcho_plugin/test_client.py`
  - `tests/honcho_plugin/test_auth_recovery.py`
  - `tests/honcho_plugin/test_cli.py`
  - `tests/plugins/test_honcho_client_config.py` (regression verification)
- **Zero Mutated Live Infra / Configs**: No edits to `_config/agent4070/hermes/*`, `.env`, Vaultwarden items, `docker-compose/honcho/`, or `intel_nuc` containers are required.
- **Cross-Plane Grounding Citations**:
  - **Secondary Spec Roots (Read-Only)**:
    - `oss/hermes-agent/openspec/specs/vaultwarden-credential-ladder/spec.md` (zero-plaintext secret hygiene & Vaultwarden precedence)
    - `O:/workspaces/openspec/specs/antigravity-vaultwarden-plugin/spec.md` (`vw_mcp_http_bridge.py` `Bearer <HONCHO_MCP_TOKEN>` parity)
    - `O:/workspaces/openspec/specs/honcho-observer-topology/spec.md` (workspace `hermes_agent4070` 7 host blocks)
    - `O:/workspaces/docker-compose/openspec/specs/honcho-integration/spec.md` (host port `:8008` deployment)
    - `O:/workspaces/oss/honcho/openspec/specs/honcho-auth/spec.md` (workspace-scoped HS256 JWTs via `generate_api_key.py --workspace-scoped`)
  - **Knowledge Base MCP Blast-Radius Docs (Pre-Fetched Phase 0)**:
    - `workspaces-docs:antigravity-vaultwarden-architecture` (`fresh`)
    - `hermes-agent-openspec:openspec/exploration/2026-08-03-honcho-jwt-key-generation` (`stale`)
    - `hermes-agent-openspec:openspec/exploration/2026-10-12-expanded-platform-observability-sentinel` (`fresh` badge, stale URL — flag for Phase 5 refresh)
    - `docker-compose-openspec:openspec/change/archived/2026-04-22-honcho-selfhost-mcp` (`stale`)
  - **Honcho Memory Recall (Coordinator Phase 0, Workspace `hermes_agent4070`)**:
    - Confirmed `intel_nuc` (`192.168.100.110:8008` + `honcho-api.ptdev.vip`), HS256 workspace-scoped JWTs (`{"w": "hermes_agent4070"}`, `no exp`), and byte-identical `HERMES_HONCHO_API_KEY == HONCHO_MCP_TOKEN` actively returning `200 OK`.
