## ADDED Requirements

### Requirement: Off-Loop Access Token Verification in HTTP and WebSocket Gates
The dashboard authentication middleware (`gated_auth_middleware`, `_serve_bearer`, `/api/plugins/` query-token verification, and cookie access-token verification) and async WebSocket upgrade token verification MUST execute `verify_session` calls off the asyncio event loop on a worker pool isolated from `asyncio`'s default executor, keeping the event loop responsive during SQLite or JWKS network I/O.

#### Scenario: Slow bearer verification does not stall event-loop heartbeats
- **WHEN** a registered session provider's `verify_session` blocks for `0.5s` (simulating SQLite contention or a JWKS HTTP fetch)
- **AND** an HTTP request with `Authorization: Bearer <token>` enters `gated_auth_middleware`
- **THEN** concurrent asyncio heartbeat ticks on the event loop MUST continue advancing throughout the verification wait
- **AND** the request MUST return HTTP 200 with `request.state.session` populated once verification succeeds

#### Scenario: Slow cookie or plugin query-token verification does not stall event-loop heartbeats
- **WHEN** a registered session provider's `verify_session` blocks for `0.5s`
- **AND** a request arrives carrying a session cookie (`hermes_session_at`) or a `/api/plugins/<name>/...` query token
- **THEN** `gated_auth_middleware` MUST offload provider verification off the event loop
- **AND** concurrent asyncio tasks MUST continue ticking without stalling

#### Scenario: WebSocket upgrade token verification executes off the event loop
- **WHEN** a gated-mode WebSocket upgrade on `/api/ws`, `/api/console`, `/api/pty`, `/api/host-terminal`, audio streams, or plugin WebSockets presents `?token=<access_token>` and the verifying provider blocks
- **THEN** the async WebSocket auth helpers (`_ws_auth_reason_async`, `_ws_auth_ok_async`, and `_ws_gate`) MUST offload verification off the event loop
- **AND** MUST preserve identical acceptance, `token_invalid`, and `token_unavailable` rejection semantics, close codes, and audit events

#### Scenario: ProviderError still yields HTTP 503 without clearing cookies
- **WHEN** an off-loop `verify_session` invocation raises `ProviderError` across all applicable providers
- **THEN** `gated_auth_middleware` MUST return HTTP 503 (`unreachable_response`) without clearing the client's session cookies

### Requirement: In-Flight-Only Access Token Verification Coalescing
Concurrent access-token verifications for the same `(provider_identity, sha256(access_token))` key SHALL coalesce onto a single in-flight worker call with zero post-completion TTL, never storing raw tokens as map keys and never caching exceptions, cancellations, or post-completion results.

#### Scenario: Parallel burst with identical access token invokes provider once
- **WHEN** `8` concurrent requests arrive carrying the same access token while the first verification is still in flight
- **THEN** the target provider's `verify_session` MUST be called exactly once for that burst
- **AND** all `8` callers MUST receive the resulting `Session` (or `None`)

#### Scenario: Revocation takes effect immediately on the next request
- **WHEN** an access token verifies successfully and its session is immediately revoked via `revoke_session`
- **THEN** a subsequent request presenting that access token MUST NOT reuse a cached positive result
- **AND** MUST observe `None` (HTTP 401 / refresh path) immediately

#### Scenario: Backing-store outage is never masked by a cached verification
- **WHEN** a token has been verified previously and the backing SQLite store or JWKS endpoint subsequently fails with `ProviderError`
- **THEN** the next verification MUST propagate `ProviderError` (HTTP 503) rather than returning a stale session

#### Scenario: Single caller cancellation does not poison sibling waiters
- **WHEN** two concurrent requests coalesce onto one in-flight verification and the first caller disconnects/cancels
- **THEN** the second waiter MUST still receive the worker's completion result
- **AND** the flight slot MUST be removed once the worker finishes and all waiters exit

### Requirement: Read-Only OIDC Session Store Verification Path
`OIDCSessionStore.verify()` SHALL query the SQLite session store via a read-only connection path that performs no directory creation, file `touch()`, or DDL statements on steady-state reads and caches the canonical `tracking_path` per store instance, while remaining fail-closed (`ProviderError`) on SQLite or OS errors.

#### Scenario: Steady-state verify avoids touch and DDL statements
- **WHEN** `OIDCSessionStore.verify(access_token)` runs against an initialized session database
- **THEN** it MUST NOT invoke `Path.mkdir`, `Path.touch`, or `CREATE TABLE` / `CREATE INDEX` statements
- **AND** it MUST pass the store instance's cached canonical `tracking_path` to `connect_tracked` so `PRAGMA database_list` and `Path.resolve()` are skipped per read

#### Scenario: Uninitialized, missing, or empty database file returns None without creating a file
- **WHEN** `OIDCSessionStore.verify(access_token)` is called when the database file does not exist OR is an uninitialized empty file whose query raises `sqlite3.OperationalError` with `"no such table"`
- **THEN** it MUST return `None` without creating a database file, parent directory, or tables

#### Scenario: Database lock, corruption, or I/O error raises ProviderError
- **WHEN** `connect_tracked` or the SQLite query raises `OSError` or a `sqlite3.Error` other than `"no such table"` (such as `"database locked"` or disk I/O error) during `verify()`
- **THEN** `OIDCSessionStore.verify()` MUST raise `ProviderError("OIDC application session store unavailable")`
