# Exploration: Fix Honcho LAN JWT Authentication (`fix-honcho-lan-jwt-auth`)

- **Date**: 2026-12-16
- **Change Slug**: `fix-honcho-lan-jwt-auth`
- **Target Project / Worktree**: `O:/workspaces/.worktrees/wt-honcho-lan-auth` (`oss/hermes-agent`, branch `fix/honcho-lan-jwt-auth`, `HEAD = 99f43244fba91e4ffe39c17bc62d7a7e202de89b`)
- **Primary `OPENSPEC_ROOT`**: `O:/workspaces/.worktrees/wt-honcho-lan-auth/openspec`
- **Author**: `@researcher` (Stage 1A Empirical Defect Exploration)
- **Status**: Complete — Ready for Stage 1B (`@designer`)

---

## 1. Executive Summary

Incident **G-01** (live `401 Invalid JWT` pausing Honcho memory sync and recall across all 7 `agent4070` profiles since `2026-12-16 14:05:06`) is **not** caused by a missing, expired, or mismatched secret. Vaultwarden already holds a valid workspace-scoped HS256 JWT (`HERMES_HONCHO_API_KEY`, byte-identical to the actively working `HONCHO_MCP_TOKEN` for workspace `hermes_agent4070`) mapped into `secrets.vaultwarden.env.HONCHO_API_KEY` across all 7 `config.yaml` files.

The mechanical root cause is an **implicit credential discard** in `plugins/memory/honcho/client.py:683-685`: when `_build_client()` sees an RFC1918/loopback/CGNAT `base_url` (`_is_local_base_url("http://192.168.100.110:8008") == True`) and finds no plaintext `apiKey` inside `honcho.json`, it **silently discards `config.api_key` (the Vaultwarden-injected `HONCHO_API_KEY`) and substitutes the literal placeholder `"local"`**. Because `192.168.100.110:8008` enforces `HTTPBearer` JWT auth (`AUTH_USE_AUTH=true`), every request fails with `401 Invalid JWT`.

Two compounding diagnostic bugs obscure the failure:
1. **`plugins/memory/honcho/session_auth.py:50-63, 143-147`**: On any `401`, `_authed_call()` unconditionally invokes `_force_reauth(failed_access_token="local")` (an OAuth refresh path) even when no OAuth grant exists and the sent bearer was `"local"`, emitting a misleading `"forcing token refresh ... token refresh did not recover"` error.
2. **`plugins/memory/honcho/cli.py:193-215, 982, 1011-1032, 847`**: `cmd_status` displays `hcfg.api_key` (masked `...<last8>`) as if the env/Vaultwarden key were active, while `_build_client()` sends `"local"`; `_show_peer_cards()` swallows the `HonchoAuthError` so `cmd_status` prints `Connection... OK` right after `Peer data unavailable`; and `cmd_setup` only treats loopback (`localhost`/`127.0.0.1`/`::1`) as local rather than `_is_local_base_url()`.

**Recommendation**: **Option A (Sub-option A1 + A3)** — preserve authenticated LAN posture on `192.168.100.110:8008`, introduce a single deep-module credential-resolution seam `resolve_effective_api_key()` in `plugins/memory/honcho/client.py` that honors self-hosted 3-segment JWTs (and explicit opt-in) from `config.api_key` on local/LAN URLs while still blocking accidental plaintext-HTTP leakage of cloud `hch-*` / opaque env keys (preserving upstream test `test_local_base_url_without_host_key_uses_placeholder`), and fix the `session_auth.py` + `cli.py` diagnostic blind spots. **Reject Option B** (disabling `AUTH_USE_AUTH` on `192.168.100.110:8008`) due to severe public-internet (`honcho-api.ptdev.vip`) and multi-workspace security exposure.

---

## 2. Architecture & Failure Flow (Mermaid)

```mermaid
sequenceDiagram
    autonumber
    participant VW as Vaultwarden (config.yaml)
    participant CFG as HonchoClientConfig<br/>client.py:276-301
    participant BLD as _build_client()<br/>client.py:648-693
    participant API as Honcho API 3.8.0<br/>192.168.100.110:8008
    participant AUTH as SessionAuthMixin<br/>session_auth.py:123-156

    VW->>CFG: get_secret("HONCHO_API_KEY") = <valid HS256 JWT>
    Note over CFG: honcho.json has baseUrl=http://192.168.100.110:8008<br/>and NO plaintext apiKey (Vaultwarden zero-plaintext policy)
    CFG->>BLD: config.api_key=<HS256 JWT>, base_url=192.168.100.110:8008

    rect rgb(255, 235, 235)
        Note over BLD: CURRENT BUG (client.py:684-685)<br/>_is_local_base_url(base_url) == True AND explicit_key is None<br/>=> DISCARDS config.api_key, substitutes api_key="local"
        BLD->>API: Authorization: Bearer local
        API-->>AUTH: HTTP 401 {"detail": "Invalid JWT"}
        AUTH->>AUTH: _force_reauth(failed_access_token="local") -> None (no OAuth grant)
        AUTH-->>AUTH: Logs misleading OAuth refresh failure; pauses sync & recall
    end

    rect rgb(232, 250, 235)
        Note over BLD: PROPOSED DEEP SEAM (Option A1 + A3)<br/>resolve_effective_api_key(config, base_url) shared by client.py & cli.py:<br/>1. Explicit honcho.json apiKey -> honor<br/>2. Local/LAN URL + 3-segment JWT or explicit opt-in -> honor config.api_key<br/>3. Local/LAN URL + non-JWT env key (e.g. cloud hch-*) -> "local" (no leak)<br/>4. Remote URL -> config.api_key
        BLD->>API: Authorization: Bearer <HS256 JWT>
        API-->>AUTH: HTTP 200 OK (workspace hermes_agent4070)
    end
```

---

## 3. Tight Red Loop (`< 5s` Empirical Reproduction)

Executed read-only against `O:/workspaces/.worktrees/wt-honcho-lan-auth` with zero temporary files created:

### Exact Command
```powershell
O:/workspaces/oss/hermes-agent/.venv/Scripts/python.exe -B -E -c "
import sys, time, types
sys.path.insert(0, 'O:/workspaces/.worktrees/wt-honcho-lan-auth')
from unittest.mock import patch

t0 = time.perf_counter()
from plugins.memory.honcho import client as hc
from plugins.memory.honcho.session_auth import SessionAuthMixin

fake_raw = {'baseUrl': 'http://192.168.100.110:8008', 'hosts': {'hermes': {'workspace': 'hermes_agent4070'}}}
cfg = hc.HonchoClientConfig(
    api_key='eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ3IjoiaGVybWVzX2FnZW50NDA3MCJ9.sig',
    workspace_id='hermes_agent4070',
    base_url='http://192.168.100.110:8008',
    host='hermes',
    raw=fake_raw,
)
captured = {}
class FakeHoncho:
    def __init__(self, **kwargs):
        captured.update(kwargs)
        self._http = types.SimpleNamespace(api_key=kwargs.get('api_key'))

fake_honcho_mod = types.ModuleType('honcho')
fake_honcho_mod.Honcho = FakeHoncho
with patch.dict(sys.modules, {'honcho': fake_honcho_mod}):
    built = hc._build_client(cfg)

print('RED_1_BUILD_CLIENT:', {
    'is_local': hc._is_local_base_url(cfg.base_url),
    'config_api_key_present': bool(cfg.api_key),
    'passed_api_key': captured.get('api_key'),
    'passed_base_url': captured.get('base_url'),
    'bug_confirmed': captured.get('api_key') == 'local' and bool(cfg.api_key),
})

class Fake401(Exception):
    status_code = 401

class FakeMgr(SessionAuthMixin):
    def __init__(self, config, honcho_client):
        self._config = config
        self.honcho = honcho_client
        self._auth_failure = None
        self._auth_notice_emitted = False

mgr = FakeMgr(cfg, built)
err = Fake401('Error code: 401 - detail: Invalid JWT')
with patch('plugins.memory.honcho.oauth.force_refresh_token', return_value=None) as mock_ref, \
     patch('plugins.memory.honcho.oauth.any_dead_grants', return_value=False):
    try:
        mgr._authed_call('get_or_create_peer', lambda: (_ for _ in ()).throw(err))
    except Exception as exc:
        print('RED_2_AUTHED_CALL:', {
            'sent_bearer': mgr.honcho._http.api_key,
            'exc_type': type(exc).__name__,
            'exc_msg': str(exc),
            'force_refresh_called': mock_ref.called,
            'force_refresh_kwargs': mock_ref.call_args.kwargs if mock_ref.called else None,
            'auth_failure_recorded': mgr._auth_failure,
            'auth_notice': mgr.pop_auth_notice(),
        })
print(f'ELAPSED_S: {time.perf_counter() - t0:.3f}')
"
```

### Observed Output (`0.836s`)
```text
Honcho get_or_create_peer hit an auth error; forcing token refresh and retrying once: Error code: 401 - detail: Invalid JWT
Honcho authentication failed and token refresh did not recover; memory sync and recall are paused until the user re-authenticates: Error code: 401 - detail: Invalid JWT
RED_1_BUILD_CLIENT: {'is_local': True, 'config_api_key_present': True, 'passed_api_key': 'local', 'passed_base_url': 'http://192.168.100.110:8008', 'bug_confirmed': True}
RED_2_AUTHED_CALL: {'sent_bearer': 'local', 'exc_type': 'HonchoAuthError', 'exc_msg': "Honcho rejected our credentials and a forced token refresh did not recover: Error code: 401 - detail: Invalid JWT. Re-authenticate with 'hermes honcho setup'.", 'force_refresh_called': True, 'force_refresh_kwargs': {'failed_access_token': 'local'}, 'auth_failure_recorded': 'Error code: 401 - detail: Invalid JWT', 'auth_notice': 'Error code: 401 - detail: Invalid JWT'}
ELAPSED_S: 0.836
```

---

## 4. Upstream Intent & Existing Unit Test Invariant Audit

### 4.1 Git Archaeology (`git log -S "_is_local_base_url"` / `git log -S "explicit_key"`)
1. **Original `_is_local_base_url()` introduction**: Extended loopback-only `"local"` placeholder handling (`localhost`, `127.0.0.1`, `::1`) to RFC1918 private IPs, link-local, ULA, and Tailscale CGNAT (`100.64.0.0/10`) so self-hosted no-auth LAN/VPN instances (e.g., `http://192.168.2.112:8000`, issue `#61661`) satisfy the `honcho-ai` SDK's non-empty `api_key` constructor requirement.
2. **Commit `606481586a0` (`2026-08-10`, Erosika — `fix(honcho): honor explicit top-level apiKey on local base_urls; warn on keyless profile host blocks`)**:
   - Explicitly fixed `#36098` / `#66125` where top-level `apiKey` in `honcho.json` was dropped for `"local"` on `AUTH_USE_AUTH=true` self-hosts.
   - Deliberately kept the restriction: *"Now any explicit key in honcho.json (host block or top level) is honored; only env-sourced keys are still treated as likely-cloud and skipped for local URLs."*
3. **Commit `a72073fff3c` (`2026-09-02`, Teknium — `refactor(honcho): collapse defensive layers in client build path`)**:
   - Consolidated the logic into `plugins/memory/honcho/client.py:683-685`:
     ```python
     raw = config.raw or {}
     explicit_key = _host_block(raw, config.host).get("apiKey") or raw.get("apiKey")
     api_key = "local" if _is_local_base_url(base_url) and not explicit_key else config.api_key
     ```

### 4.2 Exact Existing Test Invariants (`file:line`)

| Test File & Line | Test Name | Asserted Invariant | Impact of Naive `config.api_key or "local"` |
|---|---|---|---|
| `tests/honcho_plugin/test_client.py:366-383` | `test_dot_form_legacy_host_key_keeps_local_api_key` | Legacy dot-form host block `hosts["hermes.work"]["apiKey"]` is honored on `http://localhost:8000` (`#37436`). | Preserved |
| `tests/honcho_plugin/test_client.py:389-405` | **`test_local_base_url_without_host_key_uses_placeholder`** | **`HonchoClientConfig(api_key="cloud-root-key", base_url="http://localhost:8000", raw={})` MUST pass `api_key="local"` to `Honcho(...)`.** | **BREAKS!** (Would pass `"cloud-root-key"` instead of `"local"`) |
| `tests/honcho_plugin/test_client.py:411-428` | `test_local_base_url_honors_top_level_api_key` | Top-level `raw={"apiKey": "explicit-top-level-key"}` is honored on `http://localhost:8000` (`#36098`). | Preserved |
| `tests/honcho_plugin/test_client.py:593-629` | `test_lan_default_host_empty_key_uses_local_placeholder` | `baseUrl="http://192.168.2.112:8000"`, `apiKey=""`, empty env (`#61661`) MUST pass `api_key="local"`. | Preserved |
| `tests/honcho_plugin/test_client.py:636-667` | `test_self_hosted_base_url_version_stripped` | Trailing `/v3/` stripped on `192.168.1.20:38000/v3/`, `honcho.lab.internal/v12`, `honcho.my.ts.net`. | Preserved |
| `tests/plugins/test_honcho_client_config.py:148-167` | `test_named_profile_host_block_does_not_inherit_default_key` | Named profile `hermes_coder` (`baseUrl="http://192.168.1.50:8000"`) does NOT inherit `hosts.hermes.apiKey` when `HONCHO_API_KEY` is unset (`#36098`/`#66125`). | Preserved |
| `tests/honcho_plugin/test_cli.py:12-45` | `_resolve_api_key` tests | `cli.py:_resolve_api_key` checks host `apiKey` -> root `apiKey` -> `HONCHO_API_KEY` -> `"local"` for valid `baseUrl`. | Currently **diverges** from `client.py:685`! |
| `tests/honcho_plugin/test_auth_recovery.py:231-245` | `test_static_api_key_is_noop` | Static `apiKey` (`hch-v3-static`) without OAuth grant makes `force_refresh_token` a no-op returning `None`. | Preserved |

**Critical Takeaway for `@designer`**: `tests/honcho_plugin/test_client.py:389-405` explicitly guards against leaking a non-explicit cloud env key (`api_key="cloud-root-key"`) to `http://localhost:8000`. That guard has real security value: if a developer has a Honcho Cloud key (`hch-v3-...` or `hch-at-...`) in their shell environment and tests against a plaintext `http://localhost:8000` or `http://192.168.x.x` server, blindly forwarding it would leak a cloud credential over plaintext HTTP. Conversely, a **3-segment HS256 JWT** (`eyJ<header>.<payload>.<sig>`, generated by self-hosted `oss/honcho` `generate_api_key.py`) is **unambiguously a self-hosted Honcho token** (Honcho Cloud keys use `hch-` prefixes), and an explicit config opt-in (`honcho.use_env_api_key: true` / `HONCHO_LOCAL_AUTH=1`) handles any non-JWT self-hosted token without violating Vaultwarden zero-plaintext rules.

---

## 5. `2026-12-16 14:05:06` Trigger Forensics

Empirical evidence (read-only metadata + git history, zero secrets printed):

1. **Historical working state (pre-`2026-12-15 17:44:34`)**:
   - `_config/agent4070/hermes/honcho.json` previously configured `"baseUrl": "https://honcho-api.ptdev.vip"` (verified in `openspec/changes/archive/2026-09-22-honcho-asymmetric-observer-topology/configs/honcho-agent4070.json:199` and `docs/hermes-skills-workflows-plugins.html:1526`).
   - Because `honcho-api.ptdev.vip` is a DNS hostname (not an IP/localhost), `_is_local_base_url("https://honcho-api.ptdev.vip")` returned **`False`**. Therefore `client.py:685` passed Vaultwarden `HONCHO_API_KEY` directly and auth succeeded.
2. **Config mutation (`2026-12-15 17:44:34`)**:
   - `_config/agent4070/hermes/honcho.json` (untracked since commit `779c27be` on `2026-12-06`) was edited on disk (`mtime = 2026-12-15T17:44:34.960672`, `5690` bytes) to point `"baseUrl"` directly at the LAN IP `"http://192.168.100.110:8008"` while keeping zero plaintext `apiKey` fields (complying with `vaultwarden-credential-ladder/spec.md`).
   - `config.yaml` already mapped `secrets.vaultwarden.env.HONCHO_API_KEY: vw://notes/HERMES_HONCHO_API_KEY` across all 7 profiles (unchanged in commit `6519bfb9` on `2026-12-16 10:23:53`).
3. **Gateway restart (`2026-12-16 13:55:52` -> `13:59:08`)**:
   - `logs/gateway.log:5681` records gateway shutdown at `2026-12-16 13:55:52,897` and `logs/gateway.log:5682` records the new boot at `2026-12-16 13:59:08,867`, picking up `honcho.json` (`http://192.168.100.110:8008`) on `oss/hermes-agent` `HEAD = 99f43244fba`.
4. **First Honcho session init (`2026-12-16 14:05:06,052`)**:
   - `logs/agent.log:1838-1840` records the **exact first** `401 Invalid JWT` event at `2026-12-16 14:05:06,052` (continuing through `17:43:24` — `365` hits in `agent.log`, `391` hits in `errors.log`).
   - Switching `baseUrl` from `https://honcho-api.ptdev.vip` to `http://192.168.100.110:8008` flipped `_is_local_base_url()` from `False` to `True`, immediately activating the `client.py:685` silent-discard trap on the first post-restart Honcho call.

---

## 6. Option A vs Option B Security & Operational Evaluation

### 6.1 Infrastructure Exposure Proof (Non-Secret Files Only)
- `O:/workspaces/docker-compose/honcho/docker-compose.yml:17-18`:
  ```yaml
  ports:
    - "0.0.0.0:${HONCHO_API_PORT:-8008}:8000"
  ```
  Honcho API binds on **all host interfaces (`0.0.0.0:8008`)** on `intel_nuc` (`192.168.100.110`), not loopback.
- **Cloudflare Tunnel Exposure**: `https://honcho-api.ptdev.vip` routes to `192.168.100.110:8008` (confirmed in `docker-compose/openspec/workspace/explorations/2026-05-01-honcho-auth.md:4`, `docs/fleet-admin-endpoints-and-observability-directory.html:2433`, and Phase 0 Dossier Plane 4).
- **Multi-Workspace Tenancy**: The Honcho instance serves multiple distinct workspaces (`hermes_agent4070`, `hermes_asus_vb`, etc., per `openspec/changes/archive/2026-09-22-honcho-asymmetric-observer-topology/design.md:114`).
- **Existing MCP Auth Parity**: `vw_mcp_http_bridge.py` already authenticates with `Bearer <HONCHO_MCP_TOKEN>` (byte-identical to `HERMES_HONCHO_API_KEY`) to `192.168.100.110:8787` -> `192.168.100.110:8008`.

### 6.2 `plugins/memory/honcho/cli.py` Blind Spot Audit
1. **Auth display divergence (`cli.py:193-215, 982`)**: `_resolve_api_key()` honors `HONCHO_API_KEY` before `"local"`, and `cmd_status` prints `Auth: API key (...<last8>)` from `hcfg.api_key` — hiding the fact that `get_honcho_client(hcfg)` discarded it and sent `"local"`.
2. **False-positive `Connection... OK` (`cli.py:1010-1032`)**: `_show_peer_cards()` catches all exceptions and prints `Peer data unavailable: {e}`, returning normally so `cmd_status` prints `OK` immediately after a `401 HonchoAuthError`.
3. **Incomplete local detection in `cmd_setup` (`cli.py:847`)**: Hardcodes `("localhost", "127.0.0.1", "::1")` instead of `_is_local_base_url(current_url)`, misclassifying `http://192.168.100.110:8008` as `"cloud"`.

### 6.3 Comparison Matrix

| Dimension | Option A: Authenticated LAN Posture (Code Fix + Existing Vaultwarden JWT) | Option B: Disable `AUTH_USE_AUTH` on `192.168.100.110:8008` |
|---|---|---|
| **Public Internet Blast Radius** | **Zero** — `honcho-api.ptdev.vip` remains protected by HS256 `HTTPBearer`. | **CRITICAL** — exposes all workspaces, transcripts, and peer cards unauthenticated on `honcho-api.ptdev.vip` unless tunnel is torn down/gated simultaneously. |
| **LAN / Multi-Workspace Isolation** | **Preserved** — `hermes_agent4070` vs `hermes_asus_vb` remain workspace-scoped via JWT `{"w": ...}`. | **Destroyed** — any host on `192.168.100.0/24` can read/write/delete all workspaces (`0.0.0.0:8008`). |
| **Vaultwarden Zero-Plaintext Compliance** | **100% Compliant** — `HONCHO_API_KEY` stays in Vaultwarden (`config.yaml`); zero plaintext keys in `honcho.json`. | **N/A** (removes auth instead of using Vaultwarden). |
| **Secret Rotation / Config Churn** | **Zero** — Vaultwarden `HERMES_HONCHO_API_KEY` is already valid (`200 OK` proven in Phase 0). | Requires SSH mutation of `intel_nuc` `docker-compose/honcho/.env` + container restart + Cloudflare tunnel audit. |
| **Fixes Root Cause & Diagnostics** | **Yes** — fixes `client.py`, `session_auth.py`, and `cli.py` for all future LAN/VPN self-hosts. | **No** — leaves `client.py:685`, misleading OAuth error, and `cli.py` blind spots broken. |
| **Upstream Test Compatibility** | **100% Preserved** under Sub-option A1 (JWT + explicit opt-in seam). | N/A |

**Verdict**: **Select Option A (Sub-option A1 + A3)**. Option B is operationally dangerous and architecturally regressive.

---

## 7. Proposed Deep-Module Seam for `@designer` (Stage 1B Input)

Centralize credential resolution behind one deep helper in `plugins/memory/honcho/client.py` (consumed by both `_build_client()` and `cli.py:cmd_status`):

- **`resolve_effective_api_key(config: HonchoClientConfig, base_url: str | None) -> tuple[str | None, str]`** (returns `(effective_key, source_label)` where `source_label` is one of `"honcho_json"`, `"env_jwt"`, `"env_opt_in"`, `"local_placeholder"`, `"env"`, `"none"`):
  1. If `explicit_key` is set in `honcho.json` (host block or root) -> `(config.api_key, "honcho_json")`.
  2. If `_is_local_base_url(base_url)`:
     - If `config.api_key` is a structurally valid 3-segment JWT (`_looks_like_jwt(config.api_key)`: 3 non-empty base64url segments, header decodes to JSON dict with `"alg"` or starts with `eyJ`) -> `(config.api_key, "env_jwt")`.
     - Else if explicit opt-in (`honcho.use_env_api_key: true` / `HONCHO_LOCAL_AUTH=1`) and `config.api_key` is non-empty -> `(config.api_key, "env_opt_in")`.
     - Else -> `("local", "local_placeholder")` *(preserves `test_local_base_url_without_host_key_uses_placeholder` and prevents cloud `hch-*` key leakage over plaintext HTTP!)*.
  3. Else (non-local URL) -> `(config.api_key, "env" if config.api_key else "none")`.
- **`session_auth.py` diagnostic truthfulness**:
  - In `_authed_call()` / `_auth_error_message()` / `_record_auth_failure()`: check whether `failed_token == "local"` or whether an OAuth grant actually exists (`OAuthCredential.from_host_block(...)`) before logging `"forcing token refresh"` or `"token refresh did not recover"`. When `failed_token == "local"`, emit a clear message stating that placeholder `"local"` auth was rejected by an auth-enabled self-hosted server and pointing to `HONCHO_API_KEY` or `honcho.json` `apiKey`.
- **`cli.py` alignment**:
  - `cmd_status` reports the actual `effective_key` + `source_label` from `resolve_effective_api_key()`, and propagates `HonchoAuthError` from `_show_peer_cards()` so `Connection... FAILED` is printed instead of `OK`.
  - `cmd_setup` uses `_is_local_base_url(current_url)` instead of hardcoded loopback strings.

---

## 8. Negative Impact Analysis (3 Worst-Case Unintended Side-Effects)

Per `rules/skills/anti-deception-instruction.md` Rule 3:

1. **Side-Effect 1 — Accidental leakage of a Honcho Cloud key (`hch-*`) or OAuth access token over plaintext `http://localhost` / `http://192.168.x.x`**:
   - *Failure mode*: If the fix naively replaced `client.py:685` with `config.api_key or "local"`, any developer with a cloud `HONCHO_API_KEY=hch-v3-...` in their shell who connects to a plaintext local/LAN dev server would transmit their cloud key unencrypted (and break `test_local_base_url_without_host_key_uses_placeholder`).
   - *Guard & Test Plan*: Restrict automatic local-URL env-key forwarding to 3-segment JWTs (`_looks_like_jwt` requiring valid base64url JSON header with `"alg"`, explicitly rejecting `hch-*` prefixes and opaque strings) unless `honcho.use_env_api_key` / `HONCHO_LOCAL_AUTH=1` is set. Guard with unit tests asserting `hch-v3-...`, `hch-at-...`, and `"cloud-root-key"` still resolve to `"local"` on `http://localhost:8000` and `http://192.168.100.110:8008`.
2. **Side-Effect 2 — Breaking no-auth self-hosted LAN servers (`AUTH_USE_AUTH=false`) when a stale/wrong JWT is in `HONCHO_API_KEY` or when `apiKey=""` is explicitly cleared**:
   - *Failure mode*: If a user explicitly sets `hosts.<host>.apiKey: ""` in `honcho.json` to disable auth on a local server while `HONCHO_API_KEY` holds a JWT in the ambient environment, honoring the ambient JWT could override explicit host-block intent (or send an unwanted bearer).
   - *Guard & Test Plan*: Verify `_connection_fields()` / `resolve_effective_api_key()` semantics when `hosts.<host>.apiKey` is explicitly `""` vs omitted, and confirm `test_lan_default_host_empty_key_uses_local_placeholder` (`test_client.py:593-629`) and `test_named_profile_host_block_does_not_inherit_default_key` (`test_honcho_client_config.py:148-167`) remain 100% green.
3. **Side-Effect 3 — Suppressing real OAuth `401` token rotation in `SessionAuthMixin._authed_call()`**:
   - *Failure mode*: If diagnostic gating in `session_auth.py` misclassifies a valid OAuth-backed session as static/placeholder auth (e.g., due to legacy dot-form host key `hermes.work` or profile-bound `honcho.json` lookup), it would skip `_force_reauth()` and permanently pause cloud OAuth sessions on normal 1-hour access-token expiry.
   - *Guard & Test Plan*: Keep `_force_reauth()` invocation unchanged whenever an OAuth grant exists (or only skip the OAuth-refresh log/call when `failed_token == "local"` OR `OAuthCredential.from_host_block(_host_block(raw, host))` is `None`), and run the entire `tests/honcho_plugin/test_auth_recovery.py` + `tests/honcho_plugin/test_oauth.py` suites to verify zero OAuth rotation regressions.
