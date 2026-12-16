# Spec Delta: Honcho LAN JWT Authentication

## Purpose

Defines authenticated credential resolution for local, LAN, and VPN self-hosted Honcho servers without leaking cloud keys over plaintext HTTP, alongside truthful non-OAuth authentication diagnostics and Honcho CLI status and setup parity.

## ADDED Requirements

### Requirement: Explicit Config Credential Precedence
The Honcho credential resolver SHALL honor a non-empty `apiKey` configured in `honcho.json` (active host block, legacy dot-form host block, or root) for both local and remote URLs, and MUST treat an explicit empty string `apiKey` (`""` or whitespace-only) on the active host block as an explicit no-auth opt-out yielding the `"local"` placeholder on local URLs.

#### Scenario: Host-block and legacy dot-form keys take precedence on local URLs
- **WHEN** `base_url` is a local or LAN address such as `http://localhost:8000` or `http://192.168.100.110:8008`
- **AND** `honcho.json` defines a non-empty `apiKey` on the active host block (including legacy dot-form keys such as `hosts["hermes.work"]`) or at top-level root `apiKey`
- **THEN** `resolve_effective_api_key` SHALL return that configured key with provenance `"honcho_json"`

#### Scenario: Explicit empty host apiKey opts out of ambient environment JWT
- **WHEN** `base_url` is a local or LAN address such as `http://192.168.2.112:8000`
- **AND** the active host block in `honcho.json` explicitly sets `"apiKey": ""`
- **AND** `HONCHO_API_KEY` contains a 3-segment JWT or `HONCHO_LOCAL_AUTH` is enabled in the environment
- **THEN** `resolve_effective_api_key` SHALL return `("local", "local_placeholder")` without forwarding the ambient environment credential

#### Scenario: Named profile host block preserves credential isolation
- **WHEN** a named profile host block omits `apiKey`, the default `hermes` host block defines `apiKey`, and `HONCHO_API_KEY` is unset
- **THEN** the named profile SHALL NOT inherit the default host block's `apiKey` and SHALL resolve to `("local", "local_placeholder")` on a local URL

### Requirement: Self-Hosted JWT Recognition on Local and LAN URLs
When `base_url` matches local, loopback, RFC1918 private LAN, link-local, ULA, or Tailscale CGNAT addresses and `honcho.json` omits `apiKey`, `resolve_effective_api_key` SHALL honor `config.api_key` with provenance `"env_jwt"` whenever the value is a structurally valid 3-segment JWT.

#### Scenario: Vaultwarden-injected HS256 JWT authenticates LAN Honcho server
- **WHEN** `base_url` is `http://192.168.100.110:8008` (or `http://localhost:8000`, `http://100.64.0.5:8008`)
- **AND** `honcho.json` has no `apiKey` on the host block or root
- **AND** `config.api_key` is a 3-segment base64url JWT whose header decodes to a JSON object with a non-empty `alg` other than `"none"` and whose payload decodes to a JSON object
- **THEN** `resolve_effective_api_key` SHALL return `(config.api_key, "env_jwt")` and client construction SHALL pass that JWT as `api_key`

#### Scenario: Malformed or unsigned JWT values are rejected on local URLs
- **WHEN** `base_url` is a local or LAN address with no explicit `honcho.json` `apiKey` and no explicit local-auth opt-in
- **AND** `config.api_key` has fewer or more than 3 dot-separated segments, non-base64url characters, non-JSON header or payload, an empty signature, or `"alg": "none"`
- **THEN** `resolve_effective_api_key` SHALL NOT classify it as `"env_jwt"` and SHALL return `("local", "local_placeholder")`

### Requirement: Cloud Key Leak Guard and Explicit Local Opt-In
On local, LAN, or VPN URLs without an explicit `honcho.json` `apiKey`, `resolve_effective_api_key` MUST NOT forward non-JWT environment credentials (including `hch-*` cloud keys and opaque strings) by default, falling back to `("local", "local_placeholder")` unless an explicit opt-in is configured.

#### Scenario: Cloud-prefixed and opaque environment keys fall back to local placeholder
- **WHEN** `base_url` is `http://localhost:8000` or `http://192.168.100.110:8008`
- **AND** `honcho.json` defines no `apiKey` and no local-auth opt-in is enabled
- **AND** `config.api_key` is `"cloud-root-key"`, `"hch-v3-secret"`, or `"hch-at-token"`
- **THEN** `resolve_effective_api_key` SHALL return `("local", "local_placeholder")`

#### Scenario: Explicit opt-in forwards non-JWT environment key on local URLs
- **WHEN** `base_url` is a local or LAN address with no `honcho.json` `apiKey` and no explicit empty host `apiKey: ""`
- **AND** `config.api_key` is a non-empty non-JWT string
- **AND** explicit opt-in is enabled via `honcho.json` `useEnvApiKey: true` (host block or root), `config.yaml` `honcho.use_env_api_key: true`, or truthy `HONCHO_LOCAL_AUTH` (`1`, `true`, `yes`, `on`)
- **THEN** `resolve_effective_api_key` SHALL return `(config.api_key, "env_opt_in")`

#### Scenario: Remote URLs preserve standard environment credential resolution
- **WHEN** `base_url` is `None` or a non-local hostname such as `https://honcho-api.ptdev.vip` and `honcho.json` has no `apiKey`
- **THEN** `resolve_effective_api_key` SHALL return `(config.api_key, "env")` when `config.api_key` is non-empty, or `(None, "none")` when absent

#### Scenario: Client cache fingerprint tracks effective non-OAuth credential changes
- **WHEN** an in-process configuration toggles `HONCHO_LOCAL_AUTH` or adds an explicit empty host `apiKey: ""` for a non-OAuth local client
- **THEN** the per-identity client cache fingerprint SHALL change so the stale `"local"` or previous bearer client slot is evicted while OAuth refresh-token slots remain stable across access-token rotations

### Requirement: Truthful Non-OAuth and Placeholder Auth Diagnostics
When an SDK operation fails with HTTP `401` or an auth error, `SessionAuthMixin` SHALL distinguish placeholder `"local"`, non-OAuth static or JWT credentials, and OAuth-backed sessions, skipping OAuth refresh and reporting redacted, accurate remediation when no OAuth grant backs the session.

#### Scenario: Placeholder local credential rejection skips OAuth refresh
- **WHEN** an operation fails with HTTP `401` (`Invalid JWT`) and the client bearer token is `"local"`
- **THEN** `SessionAuthMixin._authed_call` SHALL NOT invoke `_force_reauth` and SHALL NOT log `"forcing token refresh"` or `"token refresh did not recover"`
- **AND** it SHALL record a redacted auth failure and raise `HonchoAuthError` stating that placeholder `"local"` auth was rejected by an auth-enabled self-hosted server and directing the operator to configure `HONCHO_API_KEY` or `honcho.json` `apiKey`

#### Scenario: Non-OAuth static or JWT credential rejection skips OAuth refresh
- **WHEN** an operation fails with HTTP `401` and the sent bearer token is a static key or JWT (not prefixed with `hch-at-`) and the active host block has no OAuth grant
- **THEN** `SessionAuthMixin._authed_call` SHALL NOT invoke `_force_reauth` and SHALL NOT claim a forced token refresh failed
- **AND** it SHALL record a redacted auth failure and raise `HonchoAuthError` identifying a static/JWT credential rejection

#### Scenario: OAuth-backed session preserves forced refresh and single retry
- **WHEN** an operation fails with HTTP `401` and either the sent/configured token has the OAuth prefix `hch-at-` or the active host block (including legacy dot-form keys) holds an OAuth grant
- **THEN** `SessionAuthMixin._authed_call` SHALL invoke `_force_reauth(failed_access_token=failed_token)` and retry the operation once on success, preserving existing OAuth recovery, dead-grant short-circuiting, and token redaction unchanged

### Requirement: Honcho CLI Status and Setup Parity
The Honcho CLI SHALL report the same effective authentication source that client construction sends, fail loudly when `cmd_status` encounters `HonchoAuthError`, and detect local or LAN deployments in `cmd_setup` using `_is_local_base_url`.

#### Scenario: Status command reports effective auth provenance truthfully
- **WHEN** `hermes honcho status` runs for a non-OAuth profile pointing at a local or LAN URL (including when `base_url` or `use_env_api_key` comes from `config.yaml`)
- **THEN** `cmd_status` SHALL resolve the credential through `resolve_effective_api_key` (and `_host_block` for legacy dot-form host blocks)
- **AND** it SHALL display `"local placeholder"` when `"local"` is effective (never masking a skipped env key as active) and a masked source label (`JWT via env/Vaultwarden`, `API key via env opt-in`, `API key via honcho.json`, or `API key via env`) when a real key is sent

#### Scenario: Status command prints FAILED on HonchoAuthError instead of OK
- **WHEN** `cmd_status` checks connectivity and `_show_peer_cards` encounters `HonchoAuthError`
- **THEN** `_show_peer_cards` SHALL re-raise `HonchoAuthError` so `cmd_status` prints `Connection... FAILED` with the redacted auth error rather than printing `Connection... OK`
- **AND** non-auth exceptions inside `_show_peer_cards` SHALL remain fail-open (`Peer data unavailable`)

#### Scenario: Setup wizard detects LAN and VPN URLs as local deployment
- **WHEN** `cmd_setup` inspects an existing host-block or root `baseUrl` set to an RFC1918 LAN IP such as `http://192.168.100.110:8008` or a Tailscale CGNAT IP such as `http://100.64.0.5:8008`
- **THEN** the deployment prompt default SHALL be `"local"` rather than `"cloud"`
