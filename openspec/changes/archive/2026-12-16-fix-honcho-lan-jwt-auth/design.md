# Design: Fix Honcho LAN JWT Authentication (`fix-honcho-lan-jwt-auth`)

## Context

See [proposal.md](proposal.md) for incident G-01 forensics (`2026-12-16 14:05:06`), the Option A vs Option B Commander Gate, and cross-plane citations.

Currently, three separate sites in `plugins/memory/honcho/` reason independently about how a local/LAN Honcho connection authenticates:
1. `plugins/memory/honcho/client.py:683-685` (`_build_client`) checks `_is_local_base_url(base_url) and not explicit_key` and silently replaces `config.api_key` with `"local"`, discarding Vaultwarden-injected HS256 JWTs.
2. `plugins/memory/honcho/session_auth.py:50-63, 123-156` (`SessionAuthMixin._authed_call`) treats every `401` as an OAuth expiry, invoking `_force_reauth(failed_access_token="local")` and emitting misleading OAuth refresh failure messages.
3. `plugins/memory/honcho/cli.py:193-215, 847, 973-982, 1011-1033` prints `hcfg.api_key` instead of the effective bearer, swallows `HonchoAuthError` inside `_show_peer_cards()`, and detects local URLs with hardcoded loopback substrings.

Existing upstream invariant `tests/honcho_plugin/test_client.py:389-405` (`test_local_base_url_without_host_key_uses_placeholder`) explicitly requires that an opaque/cloud env key (`api_key="cloud-root-key"`, `raw={}`) on `http://localhost:8000` resolves to `"local"`. Any design must fix authenticated LAN JWT deployments **without** regressing that cloud-key leak guard or breaking OAuth `401` rotation (`tests/honcho_plugin/test_auth_recovery.py`).

## Goals / Non-Goals

**Goals:**
- Consolidate all Honcho effective-credential logic behind a single deep module seam (`resolve_effective_api_key`) shared by `_build_client()`, `client_cache._credential_fingerprint()`, and `cli.cmd_status()`.
- Automatically honor structurally valid 3-segment self-hosted JWTs from `HONCHO_API_KEY` (Vaultwarden/env) on `_is_local_base_url()` endpoints, while supporting an explicit opt-in for non-JWT self-hosted tokens and respecting explicit empty host `apiKey: ""`.
- Make `SessionAuthMixin` 401 handling truthful across placeholder `"local"`, non-OAuth static/JWT, and OAuth-backed sessions with zero regression to OAuth rotation.
- Bring `cli.py` (`cmd_status`, `_show_peer_cards`, `cmd_setup`) into full parity with `client.py`.

**Non-Goals:**
- Disabling `AUTH_USE_AUTH` on `192.168.100.110:8008` (Option B — rejected).
- Mutating `_config/agent4070/hermes/honcho.json`, `config.yaml`, `.env`, Vaultwarden items, or `docker-compose/honcho/`.
- Adding JWT cryptographic signature verification inside Hermes (Hermes does not hold `AUTH_JWT_SECRET`; the Honcho API server validates HS256 signatures).

## Deep-Module & Seam Design (`codebase-design`)

Applying the `codebase-design` vocabulary (**Module**, **Interface**, **Implementation**, **Depth**, **Seam**, **Adapter**, **Leverage**, **Locality**):

### 1. External Seam: `resolve_effective_api_key` (`plugins/memory/honcho/client.py`)

Previously, credential precedence was shallowly scattered across `_build_client()`, `client_cache._credential_fingerprint()`, and `cli.cmd_status()`, causing divergence (locality failure: fixing `_build_client()` alone would leave `cmd_status` and cache keys lying).

We introduce one deep **Module** whose **Interface** lives at a clean **Seam** in `plugins/memory/honcho/client.py`:

```python
def _looks_like_jwt(value: str | None) -> bool: ...

def resolve_effective_base_url(
    config: HonchoClientConfig,
    *,
    honcho_cfg: dict[str, Any] | None = None,
) -> str | None: ...

def resolve_effective_api_key(
    config: HonchoClientConfig,
    base_url: str | None = None,
    *,
    honcho_cfg: dict[str, Any] | None = None,
) -> tuple[str | None, str]: ...
```

- **Depth & Leverage**: One narrow pure-function interface `(config, base_url, honcho_cfg) -> (effective_key, source)` hides five interacting rules:
  1. Legacy dot-form host lookup (`_host_block(raw, config.host)`).
  2. Explicit host-block opt-out detection (`"apiKey" in host_block` with empty/whitespace string).
  3. Local/LAN/VPN classification (`_is_local_base_url(base_url)`).
  4. Strict structural 3-segment JWT validation (`_looks_like_jwt`).
  5. Explicit opt-in precedence (`honcho.json` `useEnvApiKey` -> `config.yaml` `honcho.use_env_api_key` -> `HONCHO_LOCAL_AUTH` via `get_secret` with `UnscopedSecretError` fallback to `os.environ`).
- **The Deletion Test**: Deleting `resolve_effective_api_key` immediately forces all five rules to spill across three independent callers (`_build_client`, `client_cache._credential_fingerprint`, `cli.cmd_status`). It earns its keep.
- **Testability ("Accept dependencies, don't create them")**: Both `base_url` and `honcho_cfg` are injectable optional parameters, allowing deterministic unit tests with zero filesystem or `config.yaml` side effects.
- **Real Seam (Multiple Adapters / Callers)**: Three concrete consumers (`_build_client`, `client_cache._credential_fingerprint`, `cli.cmd_status`) cross the exact same seam.

#### Resolution Decision Table (`resolve_effective_api_key`)

| Priority | Condition | Returned `(effective_key, source)` |
|---|---|---|
| 1 | `host_block` explicitly contains `"apiKey"` as empty/whitespace `str` AND `_is_local_base_url(effective_url)` | `("local", "local_placeholder")` |
| 2 | Non-empty `explicit_key = host_block.get("apiKey") or raw.get("apiKey")` (when host did not explicitly clear `apiKey` with `""`) | `(config.api_key or explicit_key, "honcho_json")` |
| 3 | `_is_local_base_url(effective_url)` AND `_looks_like_jwt(config.api_key)` | `(config.api_key, "env_jwt")` |
| 4 | `_is_local_base_url(effective_url)` AND explicit opt-in (`useEnvApiKey` / `honcho.use_env_api_key` / truthy `HONCHO_LOCAL_AUTH`) AND non-empty `config.api_key` | `(config.api_key, "env_opt_in")` |
| 5 | `_is_local_base_url(effective_url)` (all other cases: cloud `hch-*`, opaque env keys, `None`) | `("local", "local_placeholder")` |
| 6 | Non-local `effective_url` (`False` / `None`) AND non-empty `config.api_key` | `(config.api_key, "env")` |
| 7 | Non-local `effective_url` AND empty/`None` `config.api_key` | `(None, "none")` |

#### `_looks_like_jwt(value: str | None) -> bool` Specification
1. Reject non-`str`, empty strings, strings with whitespace, or strings prefixed with `hch-`.
2. Split on `"."` -> require exactly 3 non-empty segments `(header_b64, payload_b64, sig_b64)`, each matching `^[A-Za-z0-9_-]+={0,2}$` (base64url).
3. Decode `header_b64` (base64url with `=` padding to mod 4) -> UTF-8 JSON -> require `isinstance(header, dict)`, `isinstance(header.get("alg"), str)`, `bool(header["alg"].strip())`, and `header["alg"].strip().lower() != "none"`.
4. Decode `payload_b64` -> UTF-8 JSON -> require `isinstance(payload, dict)`.
5. Any decode/JSON error returns `False` (fail closed to `"local"`).

### 2. Auth-Kind Dispatch Seam in `SessionAuthMixin` (`plugins/memory/honcho/session_auth.py`)

Introduce a private helper `_classify_auth_failure(self, failed_token: str | None) -> str` returning `"local_placeholder"`, `"oauth"`, or `"static"`:
1. If `failed_token == "local"` -> `"local_placeholder"` (fast-path, zero disk I/O).
2. If `oauth.is_oauth_access_token(failed_token)` or `oauth.is_oauth_access_token(getattr(self._config, "api_key", None))` -> `"oauth"` (preserves all in-memory OAuth sessions and `test_auth_recovery.py` unit fixtures where `raw={}` and `api_key="hch-at-*"`).
3. Inspect `raw = getattr(self._config, "raw", None) or {}` and `host = getattr(self._config, "host", "") or ""`: if `host and OAuthCredential.from_host_block(_host_block(raw, host)) is not None` -> `"oauth"`.
4. If `host and not raw`: check on-disk `self._bound_config_path()` via `_host_block(read_json_or_empty(path), host)`; if `OAuthCredential.from_host_block(...) is not None` -> `"oauth"`.
5. Otherwise -> `"static"`.

In `_authed_call()`:
- `"oauth"` -> exact existing `_force_reauth(failed_access_token=failed_token)` + single-retry path.
- `"local_placeholder"` -> skip `_force_reauth()`, call `_record_auth_failure(e, auth_kind="local_placeholder")`, raise `HonchoAuthError(_auth_error_message(e, auth_kind="local_placeholder")) from e`.
- `"static"` -> skip `_force_reauth()`, call `_record_auth_failure(e, auth_kind="static")`, raise `HonchoAuthError(_auth_error_message(e, auth_kind="static")) from e`.

Both `_auth_error_message(exc, *, auth_kind: str = "oauth")` and `_record_auth_failure(self, exc, *, auth_kind: str = "oauth")` default `auth_kind="oauth"` so every existing 1-arg caller remains source-compatible. All messages pass `str(exc)` through `_redact_sensitive_text(..., force=True)`.

### 3. CLI Parity Seam (`plugins/memory/honcho/cli.py`)

- **`cmd_status`**:
  - Replace `raw.get("hosts", {}).get(hcfg.host) or {}` with `_host_block(raw, hcfg.host)` when checking `OAuthCredential.from_host_block(...)`.
  - For non-OAuth profiles, load read-only `honcho_cfg = load_config_readonly().get("honcho", {})` (best-effort `{}` on error), compute `effective_url = resolve_effective_base_url(hcfg, honcho_cfg=honcho_cfg)` and `effective_key, source = resolve_effective_api_key(hcfg, effective_url, honcho_cfg=honcho_cfg)`, and format the `Auth:` line truthfully:
    - `"local_placeholder"`: `"local placeholder (non-JWT env key skipped)"` if `hcfg.api_key` else `"local placeholder (no API key sent)"`
    - `"env_jwt"`: `f"JWT via env/Vaultwarden ({_mask(effective_key or '')})"`
    - `"env_opt_in"`: `f"API key via env opt-in ({_mask(effective_key or '')})"`
    - `"honcho_json"`: `f"API key via honcho.json ({_mask(effective_key or '')})"`
    - `"env"`: `f"API key via env ({_mask(effective_key or '')})"`
    - `"none"`: `f"API key ({_mask('')})"`
- **`_show_peer_cards`**: Add `except HonchoAuthError: raise` before `except Exception as e:` so `cmd_status` hits `FAILED ({e})` on `401` while non-auth peer-card errors stay fail-open.
- **`cmd_setup`**: Resolve `current_url = hermes_host.get("baseUrl") or hermes_host.get("base_url") or cfg.get("baseUrl") or cfg.get("base_url") or ""` and set `current_deploy = "local" if _is_local_base_url(current_url) else "cloud"`.

### 4. Architecture & Data Flow Diagram

```mermaid
flowchart LR
    VW["Vaultwarden / Env<br/>HONCHO_API_KEY, HONCHO_LOCAL_AUTH"] --> CFG["HonchoClientConfig"]
    HJ["honcho.json<br/>hosts.&lt;host&gt;.apiKey, useEnvApiKey"] --> CFG
    CY["config.yaml<br/>honcho.base_url, use_env_api_key"] --> SEAM

    CFG --> SEAM["Deep Seam: resolve_effective_api_key()<br/>plugins/memory/honcho/client.py"]
    SEAM -->|"1. empty host apiKey -> local_placeholder<br/>2. explicit honcho.json -> honcho_json<br/>3. local + 3-seg JWT -> env_jwt<br/>4. local + opt-in -> env_opt_in<br/>5. local + hch-*/opaque -> local_placeholder<br/>6. remote -> env / none"| BLD["_build_client()"]
    SEAM --> CACHE["client_cache._credential_fingerprint()"]
    SEAM --> CLI["cli.cmd_status()"]

    BLD --> API["Honcho API 3.8.0<br/>192.168.100.110:8008"]
    API -->|"HTTP 401"| AUTH["SessionAuthMixin._authed_call()<br/>_classify_auth_failure()"]
    AUTH -->|"oauth"| ROT["_force_reauth() + retry once"]
    AUTH -->|"local_placeholder"| ERR1["HonchoAuthError (no OAuth refresh)<br/>placeholder local rejected"]
    AUTH -->|"static"| ERR2["HonchoAuthError (no OAuth refresh)<br/>static/JWT rejected"]
    ERR1 --> CARDS["cli._show_peer_cards()<br/>re-raises HonchoAuthError"]
    ERR2 --> CARDS
    CARDS --> FAIL["cmd_status: Connection... FAILED"]
```

## Decisions

1. **Structural 3-segment JWT auto-recognition + explicit opt-in (Sub-option A1) vs unconditional `config.api_key or "local"`**:
   - *Chosen*: A1 (`_looks_like_jwt` + `useEnvApiKey` / `honcho.use_env_api_key` / `HONCHO_LOCAL_AUTH`).
   - *Why*: Unconditional forwarding breaks upstream `test_local_base_url_without_host_key_uses_placeholder` (`test_client.py:389-405`) and leaks cloud `hch-*` credentials over plaintext `http://localhost` / `http://192.168.x.x`. Self-hosted `oss/honcho` always signs HS256 JWTs (`generate_api_key.py`), whereas Honcho Cloud uses `hch-` prefixes — giving a clean, zero-config signal for all 7 `agent4070` Vaultwarden profiles without editing `honcho.json` or `config.yaml`.
2. **Explicit empty host `apiKey: ""` wins over ambient JWT on local URLs**:
   - *Chosen*: Check `"apiKey" in host_block and isinstance(host_block["apiKey"], str) and not host_block["apiKey"].strip()` before evaluating `config.api_key`.
   - *Why*: Operators running a no-auth LAN server (`AUTH_USE_AUTH=false`) while carrying a `HONCHO_API_KEY` JWT in their shell need a deterministic host-level opt-out without unsetting process env vars, and this reinforces `test_lan_default_host_empty_key_uses_local_placeholder`.
3. **Preserve OAuth fast-path via `is_oauth_access_token` + `_host_block` check**:
   - *Chosen*: Treat `hch-at-*` tokens (on client or config) OR any host-block `OAuthCredential` as OAuth-backed; never run `_force_reauth` on `"local"` or static/JWT non-OAuth tokens.
   - *Why*: Preserves 100% compatibility with `tests/honcho_plugin/test_auth_recovery.py` (including in-memory fixtures where `raw={}` and `api_key="hch-at-x"`) while completely eliminating misleading OAuth logs on self-hosted LAN servers.
4. **Canonical Symbol Parity**: Every artifact (`proposal.md`, `spec.md`, `design.md`, `tasks.md`) uses the exact symbol names `resolve_effective_api_key`, `resolve_effective_base_url`, `_looks_like_jwt`, `_classify_auth_failure`, `useEnvApiKey`, `honcho.use_env_api_key`, and `HONCHO_LOCAL_AUTH` with zero compatibility aliases.

## Architecture Updates

### Knowledge Base 2-Hop Blast Radius (Phase 0 Pre-Fetch)
- **`workspaces-docs:antigravity-vaultwarden-architecture`** (`fresh`): Confirms `vw_mcp_http_bridge.py` authenticates to `http://192.168.100.110:8787` using `Bearer <HONCHO_MCP_TOKEN>` (byte-identical to `HERMES_HONCHO_API_KEY`). Post-archive: no breaking change; Hermes plugin now achieves bearer parity with the MCP bridge.
- **`hermes-agent-openspec:openspec/exploration/2026-08-03-honcho-jwt-key-generation`** (`stale`): Historical JWT signing reference (`AUTH_JWT_SECRET`, payload `{"p"|"w", "t"}`). Flag for Phase 5 KB checklist.
- **`hermes-agent-openspec:openspec/exploration/2026-10-12-expanded-platform-observability-sentinel`** (`fresh` badge, stale URL content): Still references `https://honcho-api.ptdev.vip/health` and JWT `exp` checks while `agent4070` uses `http://192.168.100.110:8008` with non-expiring HS256 JWTs. **Flag for Phase 5 post-archive stale-doc review.**
- **`docker-compose-openspec:openspec/change/archived/2026-04-22-honcho-selfhost-mcp`** (`stale`): Historical self-hosted Honcho MCP context. Flag for Phase 5 KB checklist.

### Graphify Phase 1 AST Blast Radius (Phase 0 Pre-Fetch; `graph.json` `163.59 MB >= 50 MB`, Test Pollution Fence Applied)
- **Architectural Hubs (`god_nodes`)**: `get_hermes_home()` (735), `load_config()` (566), `load_config_readonly()` (270), `hermes_home_key()` (233) — none mutated.
- **`plugins/memory/honcho/client.py` Production Callers (tests discarded)**:
  - `plugins/memory/honcho/__init__.py` (provider bootstrap — consumes `get_honcho_client` transparently)
  - `plugins/memory/honcho/cli.py` (updated in-scope for `cmd_status` and `cmd_setup`)
  - `plugins/memory/honcho/session.py`, `dialectic.py`, `oauth_flow.py`, `recall_sync.py` (consume `get_honcho_client` / `HonchoClientConfig` transparently; zero breaking signature changes)
- **`plugins/memory/honcho/session_auth.py` Production Callers (tests discarded)**:
  - `plugins/memory/honcho/session.py`, `session_context.py`, `session_migration.py` (all inherit `SessionAuthMixin` and call `_authed_call`; default `auth_kind="oauth"` preserves exact signature compatibility)

## Risks / Trade-offs (Negative Impact Analysis — 3 Guards)

1. **[Risk 1] Accidental plaintext-HTTP leakage of Honcho Cloud keys (`hch-v3-*`, `hch-at-*`) or opaque env keys to local/LAN dev servers** -> **Guard**: `_looks_like_jwt` strictly rejects `hch-*` prefixes, opaque strings, non-3-segment tokens, non-JSON headers/payloads, and `"alg": "none"`. Cloud/opaque env keys continue resolving to `("local", "local_placeholder")` unless explicit opt-in is configured. Verified by dedicated unit tests in `tests/honcho_plugin/test_client.py` plus preserving `test_local_base_url_without_host_key_uses_placeholder`.
2. **[Risk 2] Breaking no-auth self-hosted LAN servers (`AUTH_USE_AUTH=false`) when a stale/ambient JWT exists in `HONCHO_API_KEY` or `hosts.<host>.apiKey: ""` is explicitly cleared** -> **Guard**: `resolve_effective_api_key` checks explicit empty host-block `"apiKey": ""` *before* evaluating `config.api_key` or opt-in flags, always returning `("local", "local_placeholder")` on local URLs. Verified by new empty-host-opt-out tests plus existing `test_lan_default_host_empty_key_uses_local_placeholder` and `test_named_profile_host_block_does_not_inherit_default_key`.
3. **[Risk 3] Suppressing legitimate OAuth `401` token rotation in `SessionAuthMixin._authed_call()`** -> **Guard**: `_classify_auth_failure` treats any `hch-at-*` bearer/config token OR any host-block `OAuthCredential` (including legacy dot-form keys via `_host_block` and bound-config disk fallback) as `"oauth"`, preserving `_force_reauth()` + single-retry behavior verbatim. Verified by running the complete `tests/honcho_plugin/test_auth_recovery.py` and `tests/honcho_plugin/test_oauth.py` suites.

## Migration Plan

- **Deployment**: Standard code merge from `O:/workspaces/.worktrees/wt-honcho-lan-auth` (`fix/honcho-lan-jwt-auth`) -> `origin/main` after Stage 1C review, Commander approval, Phase 2 TDD implementation, and Phase 3 verification. Zero config, `.env`, Vaultwarden, or Docker changes are required; restarting the Hermes gateway picks up the fix and immediately restores Honcho memory sync/recall using the existing Vaultwarden `HERMES_HONCHO_API_KEY`.
- **Rollback**: Single git revert of the `plugins/memory/honcho/` commit restores prior behavior with zero schema or data migration impact.
