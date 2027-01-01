"""Hermes Agent — Web UI server: FastAPI app assembly, auth/host middleware, ``start_server``.

Route handlers live in ``web_routers/``; their helpers live in the sibling
``web_server_<concern>`` modules and are re-imported here so ``web_server.<name>``
stays the single late-binding seam tests monkeypatch (``web_deps.late``).
Usage: ``python -m hermes_cli.main web [--port 8080]``.
"""

import contextlib
from contextlib import asynccontextmanager

import asyncio
from collections import deque
import hmac
import logging
import os
import re
import secrets
import subprocess
import sys
import sysconfig
import threading
import time
import urllib.parse

from hermes_cli.install_identity import get_install_id as _shared_get_install_id
from hermes_cli.process_identity import is_desktop_owned_backend
from hermes_cli.pty_session import run_reaper
from hermes_cli import web_server_file_tickets as _file_tickets
from hermes_cli.web_server_session_token import resolve_session_token
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


from hermes_cli._startup_fast import project_root_str

PROJECT_ROOT = Path(project_root_str())
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from hermes_constants import WEBAPP_ATTACHMENT_MAX_BYTES
from hermes_cli.config import load_config
from hermes_cli.version_info import get_version_info, prefetch_version_info

try:
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse
except ImportError:
    # First try lazy-installing the dashboard extras. Only the user actually
    # running `hermes dashboard` needs fastapi+uvicorn; lazy install keeps
    # them out of every other install path. After install, re-import.
    try:
        from pm import ensure_import
        ensure_import("web")
        from fastapi import (
            FastAPI, HTTPException, Request,
        )
        from fastapi.middleware.cors import CORSMiddleware
        from fastapi.responses import JSONResponse
    except Exception:
        raise SystemExit(
            "Web UI requires fastapi and uvicorn.\n"
            "Run hermes pm repair, then restart Hermes."
        )

WEB_DIST = Path(os.environ["HERMES_WEB_DIST"]) if "HERMES_WEB_DIST" in os.environ else Path(__file__).parent / "web_dist"
_log = logging.getLogger(__name__)


from hermes_cli.web_server_lifecycle import (
    _dashboard_forwarded_allow_ips,
    _announce_launch_link,
    _eager_reconcile_own_session_db,
    _maybe_open_browser,
    _port_bind_conflict,
    _read_bound_port,
    _report_port_in_use,
    _start_parent_death_watchdog,
    _uvicorn_console_logging,
    _warm_gateway_module,
    _write_dashboard_ready_file,
    _write_machine_sentinel_line,
)


def _gateway_owns_cron(name: str, home) -> bool:
    """A gateway already ticks this profile's store with live adapters: its OWN process, or the
    live default multiplexer (a served satellite has no gateway.pid of its own). Winning the
    tick-lock race here would deliver through the standalone path (#52202, #100489, #107485)."""
    from gateway.run_sessions_only import owner_is_sessions_only
    from hermes_cli.profiles import _check_gateway_running, _served_by_running_multiplexer

    owned = _check_gateway_running(Path(home)) or (
        name != "default" and _served_by_running_multiplexer(name))
    # The dashboard relay's ``gateway run --sessions-only`` holds the home but starts no cron ticker:
    # this backend keeps ticking beside it (agent jobs still run on that gateway through ``submit``).
    return owned and not owner_is_sessions_only(Path(home))


def _start_desktop_cron_ticker(stop_event: threading.Event, interval: int = 60) -> None:
    """Tick the cron scheduler from inside a Desktop-owned dashboard backend.

    ``is_desktop_owned_backend`` holds for the SSH remote spawn (``serve
    --ssh-session-token-file``); a local Desktop attaches to the host gateway,
    whose own ticker covers every profile. That backend is not a gateway, so
    without this a cron created in the app would never fire on that host (no
    live adapters; delivery falls back to the per-platform send path). It ticks
    EVERY local profile's store like a multiplex gateway, gated per tick against
    a gateway that owns it; external providers keep the single-store behavior
    (registries are not profile-scoped). Cross-process safe: the built-in tick
    takes the per-store ``cron/.tick.lock``.

    Every profile's store is ticked, not just this backend's own (#69377's desktop sibling): the
    old per-profile Desktop backends each ticked only their own store and stopped with it, so a
    secondary profile's jobs silently stopped firing until the user next opened it ("tasks on the
    sleeping profile could be idle" — community report, Aug 2026).
    """
    from cron.scheduler_provider import InProcessCronScheduler, effective_cron_scheduler
    from hermes_constants import get_hermes_home, profile_name_for_home

    provider = effective_cron_scheduler()
    own_home = Path(get_hermes_home())
    own_name = profile_name_for_home(own_home) or "default"
    # Ownership is re-checked every tick, not once at startup, so Desktop takes over when the
    # gateway stops (#126822). A profile a plugin runs elsewhere is never ticked here, even through
    # the single-store fallback below.
    from hermes_cli.profiles_run_elsewhere import run_elsewhere_for_home
    profile_gate = lambda name, home: not _gateway_owns_cron(name, home) and run_elsewhere_for_home(home) is None

    start_kwargs: dict = {"interval": interval}
    if isinstance(provider, InProcessCronScheduler):
        try:
            from hermes_cli.profiles import profiles_to_serve

            # Same served set as the multiplexer: default + every live profile under profiles/.
            # The ticker re-enumerates this callable every cycle. Passing a
            # startup snapshot leaves deleted profiles in the scheduler until
            # restart, which both writes their removed stores and keeps stale
            # profiles alive in Desktop's background work.
            profile_homes = lambda: list(profiles_to_serve(multiplex=True))
            initial_profile_homes = profile_homes()
            if initial_profile_homes:
                # Even one profile needs the per-tick gateway gate; otherwise
                # Desktop races its dedicated gateway for the same cron store.
                start_kwargs["profile_homes"] = profile_homes
                start_kwargs["profile_gate"] = profile_gate
                from hermes_logging import enable_profile_log_routing

                enable_profile_log_routing(initial_profile_homes)
                _log.info(
                    "Desktop cron scheduler will tick %d profile(s): %s",
                    len(initial_profile_homes),
                    [name for name, _home in initial_profile_homes],
                )
        except Exception:
            # Fail open to the single-store ticker so the active profile keeps firing.
            _log.exception("Desktop cron: profile enumeration failed; ticking active profile only")
        if "profile_homes" not in start_kwargs:
            # Fail open to this backend's own store behind the same gate. A gated-out profile is
            # neither ticked nor heartbeated, so Desktop never marks the gateway's store healthy.
            start_kwargs["profile_homes"] = lambda: [(own_name, own_home)]
            start_kwargs["profile_gate"] = profile_gate
    else:
        # External providers take no per-tick gate: defer their start until the gateway is gone.
        def _owned() -> bool:
            try:
                return _gateway_owns_cron(own_name, own_home)
            except Exception:
                # Start the ticker rather than silently stand down.
                _log.warning("Desktop cron: gateway-ownership probe failed; starting the ticker", exc_info=True)
                return False

        if _owned():
            _log.info(
                "Desktop cron scheduler waiting: live gateway owns cron on this HERMES_HOME; "
                "the gateway ticks with live adapters (re-probing every %ds)", interval,
            )
            while True:
                if stop_event.wait(interval):
                    return
                if not _owned():
                    break

    _log.info("Desktop cron scheduler started (provider=%s, interval=%ds)", provider.name, interval)
    provider.start(stop_event, **start_kwargs)


# Desktop `serve` only (start_server(start_mcp_discovery_after_bind=True)):
# seconds after the READY sentinel before the MCP discovery thread starts.
_DESKTOP_MCP_DISCOVERY_DELAY_S = 1.0


from hermes_cli.web_server_app import app_lifespan


def _app_state_default(app: FastAPI, name: str, factory):
    """Return ``app.state.<name>``, lazily creating it for non-``with`` TestClient usages.

    The lifespan normally initialises these on the running event loop (an
    asyncio.Lock created at import time binds to whatever loop was active then).
    """
    try:
        return getattr(app.state, name)
    except AttributeError:
        value = factory()
        setattr(app.state, name, value)
        return value


def _get_chat_argv_lock(app: FastAPI) -> asyncio.Lock:
    return _app_state_default(app, "chat_argv_lock", asyncio.Lock)


def _get_pty_active_session_files(app: FastAPI) -> dict[str, Path]:
    return _app_state_default(app, "pty_active_session_files", dict)


class _HermesApp(FastAPI):
    def openapi(self) -> dict:
        self.version = get_version_info().base_version
        return super().openapi()


# This process's BOOT identity (``/api/health`` ``commit``) is read now, but git answers on a thread
# while the routers below import; only the OpenAPI document needs the version on the app itself.
prefetch_version_info()
# The route map sits under /api/ so both auth gates cover it: at FastAPI's default root path a loopback
# listener (or a proxy in front of one) served it to anyone. The Swagger/ReDoc pages stay off: a page
# load cannot send the session token header, and they run scripts from a CDN on this origin.
app = _HermesApp(title="Hermes Agent", version="unknown", lifespan=app_lifespan,
                 openapi_url="/api/openapi.json", docs_url=None, redoc_url=None)

from hermes_cli.dashboard_auth.body_limit import AuthBodyLimitMiddleware
from hermes_cli.dashboard_auth.ip_policy import RadarIpPolicyMiddleware

# Register first (innermost): auth gates run before this, JSON parsing after it.
app.add_middleware(AuthBodyLimitMiddleware)


# Memory-provider OAuth connect routes live in the memory layer, not here.
from hermes_cli.memory_oauth import router as _memory_oauth_router

app.include_router(_memory_oauth_router)


from hermes_cli.web_server_session_token import (
    _DASHBOARD_TOKEN_FILE,
    _get_effective_user_identity,
    _secure_token_file,
    _publish_session_token,
    _SessionTokenLock,
    resolve_session_token,
)

# Session token for sensitive endpoints. Resolution lives in the
# web_server_session_token sibling. No served page carries it: browsers receive
# their credential through a one-use launch link (``web_routers.webapp``).
_resolve_session_token = resolve_session_token
_SESSION_TOKEN = resolve_session_token()
_SESSION_HEADER_NAME = "X-Hermes-Session-Token"
_SSH_OWNER_NONCE: Optional[str] = None
_SSH_RUNTIME_PURELIB: Optional[tuple[str, int, int]] = None
_SSH_RUNTIME_MARKER: Optional[str] = None

# Startup readiness flag and grace period tracking. During the startup window
# (before routes and plugins are fully ready), authenticated endpoints return
# 503 Service Unavailable (Retry-After: 3) instead of 401 session_expired / unauthenticated,
# preventing client re-auth pop-up storms during daemon restarts.
_startup_ready: bool = False
_startup_start_monotonic: float = time.monotonic()


def is_startup_ready(app_state=None) -> bool:
    """Check if server initialization has finished or startup grace period has expired."""
    global _startup_ready, _startup_start_monotonic
    if app_state is not None and hasattr(app_state, "startup_ready"):
        if getattr(app_state, "startup_ready", False):
            return True
    elif _startup_ready:
        return True

    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly()
        grace_s = float((cfg.get("dashboard") or {}).get("startup_grace_seconds", 30.0))
    except Exception:
        grace_s = 30.0

    start_time = getattr(app_state, "startup_start_monotonic", _startup_start_monotonic) if app_state else _startup_start_monotonic
    if (time.monotonic() - start_time) >= grace_s:
        return True
    return False


def set_startup_ready(ready: bool = True, app_state=None) -> None:
    """Set server startup readiness state."""
    global _startup_ready, _startup_start_monotonic
    _startup_ready = ready
    if not ready:
        _startup_start_monotonic = time.monotonic()
    if app_state is not None:
        app_state.startup_ready = ready
        if not ready:
            app_state.startup_start_monotonic = _startup_start_monotonic
    elif hasattr(app, "state"):
        app.state.startup_ready = ready
        if not ready:
            app.state.startup_start_monotonic = _startup_start_monotonic


def _apply_ssh_session_token(token: str) -> None:
    global _SESSION_TOKEN
    if token:
        _SESSION_TOKEN = token


def _apply_ssh_owner_nonce(nonce: Optional[str]) -> None:
    global _SSH_OWNER_NONCE, _SSH_RUNTIME_PURELIB, _SSH_RUNTIME_MARKER
    _SSH_OWNER_NONCE = nonce
    _SSH_RUNTIME_PURELIB = None
    _SSH_RUNTIME_MARKER = None
    if nonce:
        try:
            purelib = sysconfig.get_paths()["purelib"]
        except (KeyError, OSError):
            return
        # Primary identity: a marker FILE in site-packages. A replaced venv
        # loses it deterministically; pip installs leave it. A bare (dev, ino)
        # snapshot alone is NOT enough: ext4 reuses directory inodes at once,
        # so `rm -rf venv && uv venv` can land on the same inode undetected.
        try:
            marker = os.path.join(purelib, f".hermes-ssh-runtime-{nonce}")
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write(f"pid={os.getpid()}\n")
            _SSH_RUNTIME_MARKER = marker
        except OSError:
            pass  # read-only site-packages — fall back to the stat snapshot
        try:
            st = os.stat(purelib)
            _SSH_RUNTIME_PURELIB = (purelib, st.st_dev, st.st_ino)
        except OSError:
            pass


def _ssh_runtime_intact() -> bool:
    if _SSH_RUNTIME_MARKER is not None:
        return os.path.isfile(_SSH_RUNTIME_MARKER)
    # Fallback (read-only site-packages): directory identity snapshot — weaker
    # (inode reuse) but catches cross-device moves and version-bump paths.
    if _SSH_RUNTIME_PURELIB is None:
        return True
    purelib, device, inode = _SSH_RUNTIME_PURELIB
    try:
        st = os.stat(purelib)
    except OSError:
        return False
    return (st.st_dev, st.st_ino) == (device, inode)


# In-browser Chat tab (/chat, /api/pty, /api/ws): always enabled. A module
# constant (not an inlined True) so the WS endpoints and SPA token injection
# share one testable seam.
_DASHBOARD_EMBEDDED_CHAT_ENABLED = True

from hermes_cli.web_upload_limit import ChatFileUploadLimitMiddleware

# Inside every auth/Host middleware: those checks run before body ingestion,
# and the receive limit runs before FastAPI can spool a multipart attachment.
app.add_middleware(ChatFileUploadLimitMiddleware)

# Endpoints that do NOT require the session token; everything else under /api/
# is gated below. Shared with the OAuth gate so the two allowlists cannot
# drift (/api/status once 401'd under the OAuth gate, breaking the portal probe).
from hermes_cli.dashboard_auth.public_paths import PUBLIC_API_PATHS as _PUBLIC_API_PATHS


def _has_valid_session_token(request: Request) -> bool:
    """True if the request carries a valid dashboard session token.

    The dedicated header avoids collisions with reverse proxies that already use
    ``Authorization`` (Caddy ``basic_auth``); the legacy Bearer path stays for
    older dashboard bundles.
    """
    from hermes_cli.web_server_boundary import matches_loopback_session_token
    state = request.app.state
    session_header = request.headers.get(_SESSION_HEADER_NAME, "")
    if session_header and matches_loopback_session_token(session_header, _SESSION_TOKEN, state):
        return True
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer ") and matches_loopback_session_token(auth[7:], _SESSION_TOKEN, state):
        return True
    # The Webapp requires an explicit credential; cookies are legacy dashboard compatibility.
    if getattr(state, "ui_surface", None) == "webapp":
        return False
    cookie = request.cookies.get("hermes_session", "") or request.cookies.get(_SESSION_HEADER_NAME, "")
    return bool(cookie) and hmac.compare_digest(cookie.encode(), _SESSION_TOKEN.encode())


# Routes that may also authenticate via ``?token=`` for Electron's remote
# "open externally" download link. Browser pages use path-bound file tickets
# instead (``web_server_file_tickets``), so the session token never lands in
# their download history or a copyable media URL. The OAuth gate still requires
# its session cookie; query credentials are only accepted by the loopback gate.
_QUERY_TOKEN_API_PATHS: frozenset[str] = frozenset({"/api/files/download"})


def _has_valid_query_token(request: Request, path: str) -> bool:
    if _file_tickets.redeem(request):
        return True
    if path not in _QUERY_TOKEN_API_PATHS and not path.startswith("/api/plugins/"):
        return False
    from hermes_cli.web_server_boundary import matches_loopback_session_token
    return matches_loopback_session_token(request.query_params.get("token", ""), _SESSION_TOKEN, request.app.state)


def _require_token(request: Request) -> None:
    """Authorize a sensitive endpoint, raising 401 if the caller isn't allowed.

    Loopback mode (``auth_required`` False): validate the SPA-injected
    ``_SESSION_TOKEN``. Gated mode: the token is NOT injected (cookie auth), and
    ``gated_auth_middleware`` already 401'd anything without a verified
    ``request.state.session`` — requiring the absent token here would make every
    ``_require_token`` endpoint unreachable behind the gate, so defer to it.
    A verified native owner (``authenticate_native_http``) is the same-user
    principal the outer seams already accepted; local Desktop runs with no
    static token, so that principal must satisfy route-local policy too.
    Hosted plugins receive this guard's decision via private IPC and request-local
    state, not via a forwarded gateway credential or a process-wide bypass.
    """
    from hermes_cli.dashboard_auth.plugin_activation import has_plugin_activation_token
    if has_plugin_activation_token(request):
        return
    if (getattr(request.state, "native_http_principal", None)
            or getattr(request.state, "hosted_http_authenticated", None) is True):
        return
    if getattr(request.app.state, "auth_required", False):
        ok = getattr(request.state, "session", None) is not None
    else:
        ok = _has_valid_session_token(request)
    if not ok:
        raise HTTPException(status_code=401, detail="Unauthorized")


from hermes_cli.web_server_boundary import (  # re-exported: web_server.<name> stays the public seam
    _DESKTOP_ATTACHMENT_WS_MAX_BYTES,
    _LOOPBACK_HOST_VALUES,
    DashboardAuthRefusal,
    _dashboard_public_hosts,
    _dashboard_public_origins,
    _desktop_loopback_auth_exempt,
    _host_header_hostname,
    _is_accepted_host,
    public_hosts_engage_gate,
    public_url_hosts,
    public_url_origins,
    should_require_auth,
)


def should_require_dashboard_auth(
    host: str,
    trusted_public_hosts: Optional[frozenset[str]] = None,
) -> bool:
    """Gate required for a non-loopback bind OR a non-loopback ``dashboard.public_url``.

    Callers may pass the already-resolved host set so startup and request
    validation share one snapshot.
    """
    if trusted_public_hosts is None:
        trusted_public_hosts = _dashboard_public_hosts()
    return should_require_auth(host) or public_hosts_engage_gate(trusted_public_hosts)


# Compress finite JSON/text payloads >= 1 KiB when the client negotiates gzip (RFC 9110 q-values).
# Registered BEFORE the auth/Host/health HTTP middlewares so it runs closest to the route
# handlers, where single-shot responses still carry exact Content-Length and ``more_body=False``
# (a BaseHTTPMiddleware inside it would turn every response into a stream, bypassing
# minimum_size). Excludes Range requests, Content-Disposition downloads, Accept-Ranges
# media, text/event-stream, WebSockets, and already-compressed types; offloads >= 128 KiB to a worker.
from fastapi.middleware.gzip import GZipMiddleware
from starlette.datastructures import Headers as _StarletteHeaders
from starlette.middleware.gzip import GZipResponder as _GZipResponder, IdentityResponder as _IdentityResponder

from hermes_cli.web_server_static_assets import offers_coding


class _NegotiatedGZipResponder(_GZipResponder):
    async def send_with_compression(self, message):
        if message["type"] == "http.response.start":
            headers = _StarletteHeaders(raw=message.setdefault("headers", []))
            if "content-disposition" in headers or "accept-ranges" in headers:
                self.initial_message = message
                # Mark started and set both flags so Starlette 1.3.1/1.6.0 and 1.10+
                # all forward exactly one response start and pass bodies uncompressed.
                self.started = True
                self.content_encoding_set = True
                self.content_type_is_excluded = True
                await self.send(self.initial_message)
                return
        await super().send_with_compression(message)


class _NegotiatedGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = _StarletteHeaders(scope=scope)
        if "range" in headers:
            await self.app(scope, receive, send)
            return
        if offers_coding(headers.get("accept-encoding", ""), "gzip"):
            scope["hermes.gzip_minimum"] = self.minimum_size
            gzip_kwargs = {
                key: getattr(self, key)
                for key in ("thread_minimum_size", "exclude_content_types")
                if hasattr(self, key)
            }
            responder = _NegotiatedGZipResponder(
                self.app, self.minimum_size, compresslevel=self.compresslevel, **gzip_kwargs
            )
        else:
            id_kwargs = (
                {"exclude_content_types": self.exclude_content_types}
                if hasattr(self, "exclude_content_types")
                else {}
            )
            responder = _IdentityResponder(self.app, self.minimum_size, **id_kwargs)
        await responder(scope, receive, send)
app.add_middleware(_NegotiatedGZipMiddleware, minimum_size=1024, compresslevel=5)

from hermes_cli.inline_http_middleware import InlineHTTPMiddleware


def _http_middleware(dispatch):
    """``@app.middleware("http")`` for a gate: no per-layer task and channel (``inline_http_middleware``)."""
    app.add_middleware(InlineHTTPMiddleware, dispatch=dispatch)
    return dispatch


@_http_middleware
async def _requested_profile_secrets(request: Request, call_next):
    """Registered before the auth middlewares (runs after every auth gate): an authenticated
    ``?profile=`` request waits off the loop for that profile's secret-source pull before its handler
    binds the scope (#152902). Public unauthenticated routes and OPTIONS preflights are skipped."""
    path = request.url.path
    if (
        request.method != "OPTIONS"
        and path.startswith("/api/")
        and path not in _PUBLIC_API_PATHS
        and (profile := request.query_params.get("profile"))
    ):
        from hermes_cli.web_server_profiles import _PULLED_FOR_REQUEST, prepare_requested_profile_secrets
        token = _PULLED_FOR_REQUEST.set(None)
        try:
            await prepare_requested_profile_secrets(profile)
            return await call_next(request)
        finally:
            _PULLED_FOR_REQUEST.reset(token)
    return await call_next(request)


@_http_middleware
async def host_header_middleware(request: Request, call_next):
    """Reject requests whose Host header doesn't match the bound interface (DNS rebinding, GHSA-ppp5-vxwm-4cf7)."""
    # app.state.bound_host is set by start_server() at listen time.
    bound_host = getattr(app.state, "bound_host", None)
    if bound_host and not _is_accepted_host(
        request.headers.get("host", ""), bound_host, getattr(app.state, "trusted_public_hosts", frozenset()),
        bool(getattr(app.state, "loopback_companion", None)),
    ):
        return JSONResponse(
            status_code=400,
            content={
                "detail": (
                    "Invalid Host header. Dashboard requests must use the "
                    "bound hostname or the configured public hostname."
                ),
            },
        )
    return await call_next(request)


# Imported here, beside the plugin gates that use it, like the other mid-module web_server_*
# groups. Not an import cycle: web_server_dashboard reaches back into this module only inside
# functions, so the position is not load-bearing. What is load-bearing is the middleware
# registration order below (the HTTP gate before the auth middlewares, so it runs after them).
from hermes_cli.web_server_dashboard import (
    PluginApiWebSocketGate, _plugin_api_name, _plugin_api_request_refused,
)
from hermes_cli.web_server_plugin_profiles import (
    async_plugin_request_scope, forward_secondary_plugin_request, plugin_request_scope,
)


@_http_middleware
async def _plugin_api_runtime_gate(request: Request, call_next):
    """Block requests to disabled plugin API routes at request time
    (:func:`_plugin_api_request_refused`).

    Registered BEFORE the auth middlewares (runs AFTER them): an unauthenticated
    caller must get auth's 401, never this 404, or the status code becomes a
    plugin-name oracle.
    """
    path = request.url.path
    plugin_name = _plugin_api_name(request.scope)
    # Only gate authenticated requests. Unauthenticated ones fall through so
    # auth_middleware / the OAuth gate return 401 first and this route can't
    # be used as a plugin-name oracle. Desktop authenticates with a native ticket.
    if plugin_name and (
        getattr(request.state, "token_authenticated", False)
        or getattr(request.state, "native_http_principal", None)
        or getattr(request.app.state, "auth_required", False)
        or _has_valid_session_token(request)
        or _has_valid_query_token(request, path)
    ):
        trace = request.scope.get("_plugin_budget_trace")
        t_gate, t_fwd, gate_ms = time.perf_counter(), 0.0, None
        refused, hosted = False, None
        try:
            async with async_plugin_request_scope(request.scope):  # a secondary profile's plugins run in its host
                refused = await _plugin_api_request_refused(plugin_name)
                gate_ms = max(0.0, (time.perf_counter() - t_gate) * 1000.0)
                if not refused:
                    t_fwd = time.perf_counter()
                    hosted = await forward_secondary_plugin_request(request, plugin_name)
        finally:
            if isinstance(trace, dict):
                if refused:
                    trace["gate_ms"], trace["gate_refused"] = (gate_ms if gate_ms is not None else max(0.0, (time.perf_counter() - t_gate) * 1000.0)), True
                elif hosted is not None:
                    trace["gate_ms"] = gate_ms if gate_ms is not None else 0.0
                    trace["handler_ms"] = max(0.0, (time.perf_counter() - t_fwd) * 1000.0)
                    trace["hosted_proxy"] = True
                else:
                    trace["gate_ms"] = max(0.0, (time.perf_counter() - t_gate) * 1000.0)
        if refused:
            return JSONResponse(status_code=404, content={"detail": "Plugin not found"})
        if hosted is not None:
            return hosted
    trace = request.scope.get("_plugin_budget_trace")
    t_handler = time.perf_counter()
    try:
        return await call_next(request)
    finally:
        if isinstance(trace, dict) and trace.get("handler_ms") is None:
            trace["handler_ms"] = max(0.0, (time.perf_counter() - t_handler) * 1000.0)


# The same gate for WebSocket upgrades: ``_http_middleware`` passes those through untouched.
app.add_middleware(PluginApiWebSocketGate)


@_http_middleware
async def _dashboard_auth_gate(request: Request, call_next):
    """OAuth gate — active only when start_server flags ``auth_required``; pass-through on loopback.

    Registered between host_header and auth_middleware: host check → cookie auth → token auth.
    """
    from hermes_cli.dashboard_auth.middleware import gated_auth_middleware
    return await gated_auth_middleware(request, call_next)


@_http_middleware
async def auth_middleware(request: Request, call_next):
    """Require the session token on all /api/ routes except the public list.

    Skipped for requests the token-auth seam already authenticated
    (``token_authenticated``) and when the OAuth gate is active — cookie auth is
    then authoritative and the loopback-only token path must not override it.
    """
    path = request.url.path
    if (
        not getattr(request.state, "token_authenticated", False)
        and not getattr(request.state, "native_http_principal", None)
        and not getattr(request.app.state, "auth_required", False)
        and path.startswith("/api/")
        and path not in _PUBLIC_API_PATHS
        and not path.startswith("/api/mcp/oauth/callback/")
    ):
        if not is_startup_ready(getattr(request.app, "state", None)):
            return JSONResponse(
                status_code=503,
                content={"detail": "Server initializing", "error": "server_initializing"},
                headers={"Retry-After": "3"},
            )
        if not _has_valid_session_token(request) and not _has_valid_query_token(request, path):
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)


@_http_middleware
async def _token_auth_seam(request: Request, call_next):
    """Outermost auth seam: bearer-token auth for opted-in routes (registered LAST = runs FIRST).

    A registered token route is owned here — authenticate, attach the principal
    + ``token_authenticated`` so downstream gates skip enforcement. Non-token
    routes pass through untouched. ``/api/peer/`` is owned by the peer-pass check instead.
    """
    from hermes_cli.dashboard_auth.peer_pass import is_peer_path, peer_pass_middleware
    if is_peer_path(request.url.path):  # only a peer pass opens it; nothing else is tried
        return await peer_pass_middleware(request, call_next)
    from hermes_cli.dashboard_auth.native_http import authenticate_native_http, native_profile_scope
    from hermes_cli.dashboard_auth.token_auth import token_auth_middleware
    rejection = await authenticate_native_http(request)
    if rejection is not None:
        return rejection
    with native_profile_scope(request):
        return await token_auth_middleware(request, call_next)


_DASHBOARD_HEALTH_WINDOW_SECONDS = 300.0


class DashboardHealth:
    """Dashboard-process health: rolling unhandled-error/5xx window + periodic self-test result.

    Feeds ``components`` on the PUBLIC ``/api/status``, so :meth:`snapshot`
    exports counts and enums only — never ``last_error_type``/``last_error_path``.
    """

    def __init__(self, window_seconds: float = _DASHBOARD_HEALTH_WINDOW_SECONDS) -> None:
        self.window_seconds = window_seconds
        self._error_times: deque[float] = deque(maxlen=256)
        self.last_error_type: Optional[str] = None
        self.last_error_path: Optional[str] = None  # internal-only, never serialized
        self.last_error_at: Optional[float] = None
        self.selftest_status: str = "unknown"  # unknown | ok | failing
        self.selftest_http_status: Optional[int] = None
        self.selftest_at: Optional[float] = None

    def record_error(self, exc_type: str, path: str) -> None:
        now = time.time()
        self._error_times.append(now)
        self.last_error_type = exc_type
        self.last_error_path = path
        self.last_error_at = now

    def record_selftest(self, passed: bool, http_status: Optional[int]) -> None:
        self.selftest_status = "ok" if passed else "failing"
        self.selftest_http_status = http_status
        self.selftest_at = time.time()

    def recent_error_count(self) -> int:
        cutoff = time.time() - self.window_seconds
        while self._error_times and self._error_times[0] < cutoff:
            self._error_times.popleft()
        return len(self._error_times)

    def snapshot(self) -> dict[str, Any]:
        """Public component payload: status enum + counts + timestamps only."""
        errors = self.recent_error_count()
        status = "degraded" if (errors or self.selftest_status == "failing") else "ok"
        return {
            "status": status,
            "recent_unhandled_errors": errors,
            "last_error_at": self.last_error_at,
            "selftest": self.selftest_status,
        }


DASHBOARD_HEALTH = DashboardHealth()


# The one layer that stays a ``BaseHTTPMiddleware``: its task is the boundary that keeps context the
# gates and routes bind (a ticket's or ``?profile=`` home) out of the server's ``send``, from which uvicorn
# starts the connection's next pipelined request, and it closes a body whose stream failed part-way.
@app.middleware("http")
async def _dashboard_health_middleware(request: Request, call_next):
    """Outermost non-CORS middleware: count unhandled exceptions and 5xx; re-raises, never alters."""
    try:
        response = await call_next(request)
    except Exception as exc:
        from storage_user_copy import error_type_name
        DASHBOARD_HEALTH.record_error(error_type_name(exc), request.url.path)
        raise
    # /api/peer and /api/room-link answers carry the gateway's status (asleep, restarting, its own
    # errors), which the gateway component reports; they say nothing about this process.
    from gateway.hosted_room_peer import ROOM_LINK_PREFIX
    from hermes_cli.dashboard_auth.peer_pass import PEER_PREFIX
    if response.status_code >= 500 and not request.url.path.startswith((PEER_PREFIX, ROOM_LINK_PREFIX)):
        DASHBOARD_HEALTH.record_error(f"http_{response.status_code}", request.url.path)
    return response


def _is_trusted_local_origin(origin: str) -> bool:
    """The dashboard app's :func:`hermes_cli.web_server_boundary.is_trusted_local_origin`."""
    from hermes_cli.web_server_boundary import is_trusted_local_origin
    return is_trusted_local_origin(origin, app.state)


class _LocalOriginCORSMiddleware(CORSMiddleware):
    def is_allowed_origin(self, origin: str) -> bool:
        return _is_trusted_local_origin(origin)


_PLUGIN_BUDGET_PREFIX = "/api/plugins/"
_PLUGIN_BUDGET_MAX_ELAPSED_MS, _PLUGIN_BUDGET_COLD_WARM_ELAPSED_MS = 250.0, 1500.0
_PLUGIN_BUDGET_ACTION_ELAPSED_MS = 5000.0
_PLUGIN_BUDGET_MAX_READ_BYTES = 5 * 1024 * 1024
_API_ROUTE_SLOW_THRESHOLD_MS = 2000.0
_ACTION_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_IO_COUNTER_WARN_INTERVAL_S = 300.0
_io_counter_warn_lock = threading.Lock()
_io_counter_last_warn_mono: float = 0.0
_win_io_lock = threading.Lock()
_win_io_bindings: Optional[tuple[Any, Any, Any]] = None


def _reset_io_counter_warn_for_tests() -> None:
    global _io_counter_last_warn_mono
    with _io_counter_warn_lock:
        _io_counter_last_warn_mono = 0.0


def _warn_io_counter_failure_once(detail: str) -> None:
    global _io_counter_last_warn_mono
    now = time.monotonic()
    with _io_counter_warn_lock:
        if _io_counter_last_warn_mono > 0.0 and (now - _io_counter_last_warn_mono) < _IO_COUNTER_WARN_INTERVAL_S:
            return
        _io_counter_last_warn_mono = now
    _log.warning("read_process_io_counters probe failed (rate-limited 300s): %s", detail)


def _get_win32_io_bindings():
    """Lazily initialize typed Win64 GetCurrentProcess / GetProcessIoCounters bindings."""
    global _win_io_bindings
    if _win_io_bindings is not None:
        return _win_io_bindings
    with _win_io_lock:
        if _win_io_bindings is not None:
            return _win_io_bindings
        import ctypes
        from ctypes import wintypes

        class _WinIoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_current_process = kernel32.GetCurrentProcess
        get_current_process.argtypes = []
        get_current_process.restype = wintypes.HANDLE
        get_process_io_counters = kernel32.GetProcessIoCounters
        get_process_io_counters.argtypes = [wintypes.HANDLE, ctypes.POINTER(_WinIoCounters)]
        get_process_io_counters.restype = wintypes.BOOL
        _win_io_bindings = (_WinIoCounters, get_current_process, get_process_io_counters)
        return _win_io_bindings


def _raw_read_process_io_counters() -> tuple[int, int]:
    if sys.platform == "win32":
        import ctypes

        struct_cls, get_cur, get_io = _get_win32_io_bindings()
        counters = struct_cls()
        if not get_io(get_cur(), ctypes.byref(counters)):
            err = ctypes.get_last_error()
            raise OSError(err, f"GetProcessIoCounters returned FALSE (winerror={err})")
        return int(counters.ReadOperationCount), int(counters.ReadTransferCount)

    proc_io = Path("/proc/self/io")
    if proc_io.is_file():
        read_ops = 0
        read_bytes = 0
        for line in proc_io.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("syscr:"):
                read_ops = int(line.split(":", 1)[1].strip())
            elif line.startswith("read_bytes:"):
                read_bytes = int(line.split(":", 1)[1].strip())
        return read_ops, read_bytes
    import resource  # type: ignore[import-not-found]

    return 0, int(getattr(resource.getrusage(resource.RUSAGE_SELF), "ru_inblock", 0)) * 512


def read_process_io_counters() -> tuple[int, int]:
    """Return ``(read_ops, read_bytes)`` for the current process with typed Win64/POSIX probing."""
    try:
        return _raw_read_process_io_counters()
    except Exception as exc:
        _warn_io_counter_failure_once(f"{type(exc).__name__}: {exc}")
        return 0, 0


def _process_read_bytes() -> int:
    """Best-effort current-process cumulative disk read bytes."""
    return read_process_io_counters()[1]


async def _eval_loop_lag_ms(probe) -> float:
    if probe is not None:
        val = probe()
        if asyncio.iscoroutine(val):
            val = await val
        return max(0.0, float(val))
    t_yield = time.perf_counter()
    await asyncio.sleep(0)
    return max(0.0, (time.perf_counter() - t_yield) * 1000.0)


def _extract_response_header(headers, target_lower: bytes) -> str:
    for raw_k, raw_v in headers or ():
        k = raw_k.lower() if isinstance(raw_k, (bytes, bytearray)) else str(raw_k).encode("latin-1", "ignore").lower()
        if k == target_lower:
            return (
                raw_v.decode("latin-1", "replace")
                if isinstance(raw_v, (bytes, bytearray))
                else str(raw_v)
            ).strip()
    return ""


class ApiSlowRouteMiddleware:
    """Pure-ASGI telemetry middleware emitting staged [API_ROUTE_SLOW] on non-plugin /api/* routes."""

    def __init__(self, asgi_app, *, threshold_ms: float = _API_ROUTE_SLOW_THRESHOLD_MS,
                 relay_threshold_ms: float = 5000.0, external_git_threshold_ms: float = 5000.0,
                 clock=time.perf_counter, loop_lag_probe=None, logger=None) -> None:
        self.app, self.threshold_ms = asgi_app, float(threshold_ms)
        self.relay_threshold_ms, self.external_git_threshold_ms = float(relay_threshold_ms), float(external_git_threshold_ms)
        self._clock, self._loop_lag_probe, self._logger = clock, loop_lag_probe, logger

    async def __call__(self, scope, receive, send) -> None:
        path = str(scope.get("path") or "") if scope.get("type") == "http" else ""
        if not path.startswith("/api/") or path.startswith(_PLUGIN_BUDGET_PREFIX):
            await self.app(scope, receive, send)
            return
        from tools.sliced_delegation import (
            RELAY_HOP_ORIGIN_HEADER, RELAY_INSTANCE_NONCE, RELAY_SELF_HEADER,
            bind_api_slow_trace, classify_api_slow_outcome, classify_api_slow_route_class, reset_api_slow_trace,
        )
        method = str(scope.get("method") or "GET")
        is_self_hop = _extract_response_header(scope.get("headers"), RELAY_HOP_ORIGIN_HEADER.encode("ascii")) == RELAY_INSTANCE_NONCE
        route_class, eff_threshold = classify_api_slow_route_class(
            method, path, local_threshold_ms=self.threshold_ms,
            relay_threshold_ms=self.relay_threshold_ms, external_git_threshold_ms=self.external_git_threshold_ms)
        status_code, is_sse, x_cache, trace = 500, False, "", {}
        token = bind_api_slow_trace(trace)

        async def _tracking_send(message) -> None:
            nonlocal status_code, is_sse, x_cache
            if message.get("type") == "http.response.start":
                status_code, hdrs = int(message.get("status", 200)), message.get("headers")
                is_sse = _extract_response_header(hdrs, b"content-type").lower().startswith("text/event-stream")
                x_cache = _extract_response_header(hdrs, b"x-cache").lower()
                if is_self_hop:
                    message = {**message, "headers": [*(hdrs or ()), (RELAY_SELF_HEADER.encode("ascii"), b"1")]}
            await send(message)

        t0 = self._clock()
        try:
            await self.app(scope, receive, _tracking_send)
        finally:
            reset_api_slow_trace(token)
            elapsed_ms = max(0.0, (self._clock() - t0) * 1000.0)
            if not is_sse and not (route_class == "relay_proxy" and trace.get("self_relay")) and elapsed_ms > eff_threshold:
                loop_lag_ms = await _eval_loop_lag_ms(self._loop_lag_probe)
                queue_wait_ms = max(0.0, float(trace.get("queue_wait_ms") or 0.0))
                handler_ms, pool_name = max(0.0, elapsed_ms - queue_wait_ms - loop_lag_ms), str(trace.get("pool") or "none")
                raw_cache = str(trace.get("cache_status") or "none")
                cache_status = raw_cache if raw_cache != "none" else ("not-modified" if status_code == 304 else (x_cache or "none"))
                outcome_class = classify_api_slow_outcome(
                    route_class=route_class, status_code=status_code, elapsed_ms=elapsed_ms, threshold_ms=eff_threshold,
                    loop_lag_ms=loop_lag_ms, queue_wait_ms=queue_wait_ms, cache_status=cache_status)
                (self._logger or _log).warning(
                    "[API_ROUTE_SLOW] method=%s path=%s elapsed_ms=%.2f status=%d loop_lag_ms=%.2f threshold_ms=%.1f "
                    "queue_wait_ms=%.2f handler_ms=%.2f pool=%s route_class=%s cache_status=%s outcome_class=%s",
                    method, path, elapsed_ms, status_code, loop_lag_ms, eff_threshold, queue_wait_ms, handler_ms,
                    pool_name, route_class, cache_status, outcome_class)


class PluginApiBudgetMiddleware:
    """Pure-ASGI telemetry middleware emitting [PLUGIN_BUDGET_EXCEEDED] on /api/plugins/* breaches."""

    def __init__(self, asgi_app, *, max_elapsed_ms: float = _PLUGIN_BUDGET_MAX_ELAPSED_MS,
                 max_action_elapsed_ms: float = _PLUGIN_BUDGET_ACTION_ELAPSED_MS,
                 max_cold_warm_elapsed_ms: float = _PLUGIN_BUDGET_COLD_WARM_ELAPSED_MS,
                 max_read_bytes: int = _PLUGIN_BUDGET_MAX_READ_BYTES, clock=time.perf_counter,
                 read_bytes_reader=None, io_counters_reader=read_process_io_counters,
                 loop_lag_probe=None, logger=None) -> None:
        self.app, self.max_elapsed_ms = asgi_app, float(max_elapsed_ms)
        self.max_action_elapsed_ms = float(max_action_elapsed_ms)
        self.max_cold_warm_elapsed_ms = float(max_cold_warm_elapsed_ms)
        self.max_read_bytes, self._clock = int(max_read_bytes), clock
        self._read_bytes_reader, self._io_counters_reader = read_bytes_reader, io_counters_reader
        self._loop_lag_probe, self._logger = loop_lag_probe, logger

    def _read_counters(self) -> tuple[int, int]:
        if self._read_bytes_reader is not None:
            return 0, int(self._read_bytes_reader())
        ops, rbytes = self._io_counters_reader()
        return int(ops), int(rbytes)

    @staticmethod
    def _classify_outcome(
        *, status_code: int, gate_refused: bool, read_bytes_delta: int, max_read_bytes: int,
        cache_status: str, handler_ms: float, over_time: bool, hosted_proxy: bool = False,
        elapsed_ms: float = 0.0, max_cold_warm_elapsed_ms: float = _PLUGIN_BUDGET_COLD_WARM_ELAPSED_MS,
    ) -> str | None:
        if gate_refused and status_code == 404:
            custom_io_breach = max_read_bytes != _PLUGIN_BUDGET_MAX_READ_BYTES and read_bytes_delta > max_read_bytes
            return "disabled_plugin_404" if (over_time or custom_io_breach) else None
        if status_code == 504:
            return "handler_timeout"
        if status_code in (500, 502, 503):
            return "upstream_failure"
        # Process counters include unrelated concurrent reads, and hosted plugins run disk I/O
        # in plugin_host_child. Exempt only the default 5 MiB process-wide budget.
        cache_hit = status_code == 304 or cache_status in ("hit", "304")
        exempt_io = max_read_bytes == _PLUGIN_BUDGET_MAX_READ_BYTES and (
            hosted_proxy or (cache_hit and (not over_time or handler_ms < 50.0))
        )
        if read_bytes_delta > max_read_bytes and not exempt_io:
            return "io_budget_exceeded"
        if cache_status == "warming":
            return "cold_warm" if elapsed_ms > max_cold_warm_elapsed_ms else None
        if not over_time:
            return None
        if cache_hit or cache_status in ("stale-revalidating", "not-modified"):
            return "slow_cache_hit"
        return "slow_ok"

    async def __call__(self, scope, receive, send) -> None:
        path = str(scope.get("path") or "") if scope.get("type") == "http" else ""
        if not path.startswith(_PLUGIN_BUDGET_PREFIX):
            await self.app(scope, receive, send)
            return

        parts = path.split("/")
        plugin_name = parts[3] if len(parts) > 3 and parts[3] else "unknown"
        method = str(scope.get("method") or "GET")
        budget_ms = self.max_action_elapsed_ms if method.upper() in _ACTION_HTTP_METHODS else self.max_elapsed_ms
        status_code, x_cache_header = 500, ""
        trace: dict[str, Any] = {
            "gate_ms": 0.0, "gate_refused": False, "handler_ms": None,
            "hosted_proxy": False, "dep_ms": 0.0, "proxy_wait_ms": 0.0,
        }
        scope["_plugin_budget_trace"] = trace

        async def _tracking_send(message) -> None:
            nonlocal status_code, x_cache_header
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 200))
                x_cache_header = _extract_response_header(message.get("headers"), b"x-cache").lower()
            await send(message)

        t0 = self._clock()
        ops_before, bytes_before = self._read_counters()
        try:
            await self.app(scope, receive, _tracking_send)
        finally:
            elapsed_ms = max(0.0, (self._clock() - t0) * 1000.0)
            ops_after, bytes_after = self._read_counters()
            scope.pop("_plugin_budget_trace", None)
            read_ops_delta, read_bytes_delta = max(0, ops_after - ops_before), max(0, bytes_after - bytes_before)
            if elapsed_ms > budget_ms or read_bytes_delta > self.max_read_bytes:
                loop_lag_ms = await _eval_loop_lag_ms(self._loop_lag_probe)
                gate_ms = max(0.0, float(trace.get("gate_ms") or 0.0))
                dep_ms = max(0.0, float(trace.get("dep_ms") or 0.0))
                proxy_wait_ms = max(0.0, float(trace.get("proxy_wait_ms") or 0.0))
                raw_handler_ms = trace.get("handler_ms")
                handler_ms = max(0.0, float(raw_handler_ms)) if raw_handler_ms is not None else max(0.0, elapsed_ms - gate_ms - loop_lag_ms)
                cache_status = "not-modified" if status_code == 304 else (x_cache_header or "miss")
                outcome_class = self._classify_outcome(
                    status_code=status_code, gate_refused=bool(trace.get("gate_refused")),
                    read_bytes_delta=read_bytes_delta, max_read_bytes=self.max_read_bytes,
                    cache_status=cache_status, handler_ms=handler_ms, over_time=elapsed_ms > budget_ms,
                    hosted_proxy=bool(trace.get("hosted_proxy")), elapsed_ms=elapsed_ms,
                    max_cold_warm_elapsed_ms=self.max_cold_warm_elapsed_ms)
                if outcome_class is not None:
                    (self._logger or _log).warning(
                        "[PLUGIN_BUDGET_EXCEEDED] plugin=%s method=%s path=%s elapsed_ms=%.2f "
                        "read_bytes_delta=%d read_bytes=%d status=%d proc_read_ops_delta=%d gate_ms=%.2f "
                        "handler_ms=%.2f loop_lag_ms=%.2f cache_status=%s outcome_class=%s budget_ms=%.1f "
                        "dep_ms=%.2f proxy_wait_ms=%.2f",
                        plugin_name, method, path, elapsed_ms, read_bytes_delta, read_bytes_delta,
                        status_code, read_ops_delta, gate_ms, handler_ms, loop_lag_ms, cache_status,
                        outcome_class, budget_ms, dep_ms, proxy_wait_ms)


# Registered inside _LocalOriginCORSMiddleware and RadarIpPolicyMiddleware so CORS preflights
# and IP-policy denies remain outermost (Starlette runs last-added middleware first).
app.add_middleware(ApiSlowRouteMiddleware)
app.add_middleware(PluginApiBudgetMiddleware)

# CORS: the trusted loopback origins only (web_server_boundary.is_trusted_local_origin, the same
# rule the WebSocket Origin gate applies). allow_origins=["*"] on 0.0.0.0 would let any website
# read/modify config and secrets; any local port would let a page on another port read
# index.html's session token.
#
# Registered AFTER every HTTP middleware above so it is the
# *outermost* middleware (Starlette's onion: last-added runs first).
# Without this, an OPTIONS preflight from a cross-origin SPA hits the auth
# middlewares before CORS can answer, producing 401 instead of 204 + headers.
app.add_middleware(_LocalOriginCORSMiddleware, allow_methods=["*"], allow_headers=["*"])

# Radar IP policy ingress deny: registered after CORS so it is the outermost layer (a blocked client never
# reaches host-header, auth, body-limit or audit work). Read-only on the policy file; see dashboard_auth/ip_policy.py.
app.add_middleware(RadarIpPolicyMiddleware)


# Authenticated-route self-test: one in-process request per minute against a
# cheap DB-touching route, catching "liveness fine but every authed request 500s".
_DASHBOARD_SELFTEST_INTERVAL_SECONDS = 60.0
_DASHBOARD_SELFTEST_ROUTE = "/api/sessions?limit=1"


async def _dashboard_selftest_once() -> None:
    """Run one authenticated in-process self-test request and record it."""
    try:
        import httpx
    except ImportError:
        return  # optional dependency — leave status "unknown"
    try:
        # Loopback base_url so the Host-header middleware accepts the request.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            resp = await client.get(_DASHBOARD_SELFTEST_ROUTE, headers={_SESSION_HEADER_NAME: _SESSION_TOKEN})
        DASHBOARD_HEALTH.record_selftest(resp.status_code == 200, resp.status_code)
    except Exception:
        DASHBOARD_HEALTH.record_selftest(False, None)


async def _dashboard_selftest_loop() -> None:
    """Periodic self-test driver started from the lifespan."""
    try:
        import httpx
    except ImportError:
        _log.debug("httpx unavailable — dashboard self-test disabled")
        return
    while True:
        await asyncio.sleep(_DASHBOARD_SELFTEST_INTERVAL_SECONDS)
        # OAuth-gated binds don't honour the session token; the probe would false-alarm 401.
        if getattr(app.state, "auth_required", False):
            continue
        await _dashboard_selftest_once()




# Action registries/spawner are owned by web_server_gateway; routers and tests reach them
# there, so this module reads them through the module too (one patch seam).
from hermes_cli import web_server_gateway as _gateway_mod
from hermes_cli.web_server_gateway import _ACTION_LOG_FILES, _terminate_desktop_managed_gateway
from hermes_cli.web_server_sessions import _auto_archive_ticker_loop
from hermes_cli.web_server_chat import PTY_REGISTRY
from hermes_cli.web_server_dashboard import (
    _discover_dashboard_plugins, _mount_plugin_api_routes, mount_spa,
)


_GATEWAY_HEALTH_URL = os.getenv("GATEWAY_HEALTH_URL")
_GATEWAY_HEALTH_TIMEOUT_MAX = 1.0
try:
    _GATEWAY_HEALTH_TIMEOUT = float(os.getenv("GATEWAY_HEALTH_TIMEOUT", "1"))
except (ValueError, TypeError):
    _log.warning(
        "Invalid GATEWAY_HEALTH_TIMEOUT value %r — using default 1.0s",
        os.getenv("GATEWAY_HEALTH_TIMEOUT"),
    )
    _GATEWAY_HEALTH_TIMEOUT = 1.0
if _GATEWAY_HEALTH_TIMEOUT <= 0:
    _log.warning(
        "Invalid non-positive GATEWAY_HEALTH_TIMEOUT value %.3fs — using default 1.0s",
        _GATEWAY_HEALTH_TIMEOUT,
    )
    _GATEWAY_HEALTH_TIMEOUT = 1.0
elif _GATEWAY_HEALTH_TIMEOUT > _GATEWAY_HEALTH_TIMEOUT_MAX:
    _log.warning(
        "Capping GATEWAY_HEALTH_TIMEOUT %.3fs to %.3fs for dashboard liveness probes",
        _GATEWAY_HEALTH_TIMEOUT,
        _GATEWAY_HEALTH_TIMEOUT_MAX,
    )
    _GATEWAY_HEALTH_TIMEOUT = _GATEWAY_HEALTH_TIMEOUT_MAX


_MANAGED_FILE_MAX_BYTES = 100 * 1024 * 1024
_FS_DATA_URL_MAX_BYTES = WEBAPP_ATTACHMENT_MAX_BYTES
# Multipart uploads stream to a temp file in fixed chunks and rename into
# place: constant memory, no base64 inflation, no proxy body-size 502s (NS-501).
_UPLOAD_CHUNK_BYTES = 1024 * 1024

# Stable install identity for /api/status: one uuid4 hex per physical install,
# persisted under the ROOT Hermes home (not the profile HERMES_HOME) so every
# profile reports the same id and the desktop can collapse duplicate roster rows
# for one backend. Must never change across restarts, so cached per process.
_INSTALL_ID_CACHE: dict[str, Optional[str]] = {"root": None, "value": None}


def get_install_id() -> Optional[str]:
    """Process-lifetime-cached stable install id."""
    return _shared_get_install_id(cache=_INSTALL_ID_CACHE)


# Slice 4 / Module D3: synchronous git / sqlite / filesystem probes run on a bounded 4-worker pool via
# ``offload_probe`` (``asyncio.to_thread`` semantics) so the dashboard event loop never blocks on them and the
# loop-heartbeat watchdog below keeps its stall p99 < 1.0s. Routers import the seam from here.
from tools.sliced_delegation import PROBE_POOL_MAX_WORKERS, STATUS_PROBE_POOL_MAX_WORKERS, offload_probe, offload_status_probe, probe_pool, status_probe_pool
async def offload_eager_reconcile() -> None:
    """Run eager state.db schema reconcile on the bounded probe pool."""
    return await offload_probe(_eager_reconcile_own_session_db)
# A finished ``gateway-restart`` child does not mean the gateway is back (it
# exits once the restart is handed off), so in-flight reuse stops coalescing
# exactly when a stale frontend re-fires every few seconds (#89034: 77 restarts,
# state.db corrupted mid-FTS5-write). MAINTAINER DECISION: a fixed window, not
# "until healthy" — a gateway that never returns must not leave the action
# inert. 10s is above the ~3.5s storm spacing and below an operator's retry.
GATEWAY_RESTART_COOLDOWN_SECONDS = 10.0

# ``(monotonic spawn time, Popen, command)`` of the last restart. Deliberately
# NOT read from ``_ACTION_PROCS``: entries there vanish when the child exits.
_LAST_GATEWAY_RESTART: Optional[tuple[float, subprocess.Popen, tuple[str, ...]]] = None


def _spawn_gateway_restart(profile: Optional[str] = None, *, interrupt: bool = False) -> tuple[subprocess.Popen, bool]:
    """Spawn ``hermes gateway restart``, reusing an in-flight or recent restart.

    Concurrent children race each other on the kill-and-start path, so a live
    child is reused; requests within ``GATEWAY_RESTART_COOLDOWN_SECONDS`` for the
    same profile coalesce onto the last spawn too (#89034). This process stops
    nothing itself: the child decides whether the restart is even allowed
    (``_cmd_restart``'s multiplexer guard), so the orphan reap (#77276) runs
    there, after that guard — reaping here killed the profile's gateway and then
    the child refused to start a replacement (#125394). Returns ``(proc, reused)``.
    """
    global _LAST_GATEWAY_RESTART

    # ``interrupt``: ``POST /api/gateway/restart`` is the user-commanded force path that supersedes a
    # drain (D6 of the safe-shutdown plan, 19b26244046); a config-save auto-restart is not, and its
    # child refuses while sessions are live.
    subcommand = _gateway_mod._gateway_subcommand(profile, "restart") + ["--interrupt"] * interrupt
    existing = _gateway_mod._ACTION_PROCS.get("gateway-restart")
    if existing is not None and existing.poll() is None:
        existing_command = _gateway_mod._ACTION_COMMANDS.get("gateway-restart")
        if existing_command is None or existing_command == tuple(subcommand):
            return existing, True
        raise RuntimeError("gateway restart already in progress for another profile")

    recent = _LAST_GATEWAY_RESTART
    if recent is not None:
        spawned_at, recent_proc, recent_command = recent
        age = time.monotonic() - spawned_at if recent_command == tuple(subcommand) else None
        if age is not None and age < GATEWAY_RESTART_COOLDOWN_SECONDS:
            _log.info(
                "Coalescing gateway restart: one was started %.1fs ago "
                "(pid %s) and the gateway may still be coming back; not "
                "spawning another (#89034).",
                age,
                getattr(recent_proc, "pid", "?"),
            )
            return recent_proc, True

    proc = _gateway_mod._spawn_hermes_action(subcommand, "gateway-restart")
    _LAST_GATEWAY_RESTART = (time.monotonic(), proc, tuple(subcommand))
    return proc, False


# Collapses repeated identical ElevenLabs voice-list failures (the desktop
# re-polls on every settings focus) to one log line; re-arms on success or a
# changed signature.
_voice_list_last_error: Optional[str] = None


def _voice_list_error_logged_once(signature: Optional[str]) -> bool:
    """True if ``signature`` is new and should be logged now; ``None`` clears the latch."""
    global _voice_list_last_error
    if signature is None:
        _voice_list_last_error = None
        return False
    if signature == _voice_list_last_error:
        return False
    _voice_list_last_error = signature
    return True


_ACTION_LOG_FILES.setdefault("computer-use-grant", "action-computer-use-grant.log")

# Cache discovered plugins per-process (refresh on explicit re-scan).
_dashboard_plugins_cache: Optional[list] = None


def _get_dashboard_plugins(force_rescan: bool = False) -> list:
    """The active scope's dashboard plugins: a secondary profile's are its own (PLG-3)."""
    global _dashboard_plugins_cache
    from hermes_cli.web_server_plugin_profiles import profile_dashboard_plugins, secondary_profile_home
    home = secondary_profile_home()
    if home is not None:
        return profile_dashboard_plugins(home, force_rescan)
    stale = _dashboard_plugins_cache is None or force_rescan or any(
        not Path(p["_dir"]).is_dir() for p in _dashboard_plugins_cache
    )
    if stale:
        _dashboard_plugins_cache = _discover_dashboard_plugins()
    return _dashboard_plugins_cache


# Router mounting. ORDER IS ROUTE-MATCHING ORDER: literal paths must land before
# templated siblings (e.g. /api/sessions/bulk-delete before /api/sessions/{id}).
from hermes_cli.web_routers import (
    files as _files_routes,
    report_export as _report_export_routes,
    git as _git_routes,
    linear as _linear_routes,
    local_models as _local_models_routes,
    status as _status_routes,
    cloud as _cloud_routes,
    actions as _actions_routes,
    audio as _audio_routes,
    display as _display_routes,
    sessions as _sessions_routes,
    profiles as _profiles_routes,
    memory_providers as _memory_providers_routes,
    memory_pending as _memory_pending_routes,
    config_env as _config_env_routes,
    models as _models_routes,
    messaging as _messaging_routes,
    messaging_relay as _messaging_relay_routes,
    oauth as _oauth_routes,
    cron as _cron_routes,
    mcp as _mcp_routes,
    ops as _ops_routes,
    transfer as _transfer_routes,
    skills as _skills_routes,
    tools as _tools_routes,
    analytics as _analytics_routes,
    chat_ws as _chat_ws_routes,
    chat_workspaces as _chat_workspaces_routes,
    dashboard_ui as _dashboard_ui_routes,
    webapp as _webapp_routes,
    shared_metrics as _shared_metrics_routes,
    delegation as _delegation_routes,
    webapp_access as _webapp_access_routes,
    ui_preferences as _ui_preferences_routes,
    gateway_connections as _gateway_connections_routes,
    gateway_connections_reach as _gateway_connections_reach_routes,
    webapp_relay_proxy as _webapp_relay_proxy_routes,
    peer as _peer_routes,
    room_link as _room_link_routes,
    library_items as _library_items_routes,
)

import hermes_cli.web_routers.desktop_plugins as _desktop_plugin_routes
import hermes_cli.web_routers.uploads as _upload_routes
from fastapi import Depends as _Depends
from hermes_cli.web_server_surface import private_launch, route_on as _route_on

app.include_router(_files_routes.router)
app.include_router(_report_export_routes.router)
# The Webapp's routes exist only on the surfaces whose policy names them (404 elsewhere).
app.include_router(_upload_routes.router, dependencies=[_Depends(_route_on("browser_files"))])
app.include_router(_desktop_plugin_routes.router, dependencies=[_Depends(_route_on("desktop_plugins"))])
app.include_router(_git_routes.router)
app.include_router(_linear_routes.router)
app.include_router(_local_models_routes.router)
app.include_router(_status_routes.router)
app.include_router(_cloud_routes.router)
app.include_router(_actions_routes.router)
app.include_router(_audio_routes.router)
app.include_router(_display_routes.router)
app.include_router(_actions_routes.status_router)
app.include_router(_sessions_routes.list_router)
app.include_router(_profiles_routes.sessions_router)
app.include_router(_sessions_routes.search_router)
app.include_router(_memory_providers_routes.router)
app.include_router(_memory_pending_routes.router)
app.include_router(_config_env_routes.config_router)
app.include_router(_models_routes.router)
app.include_router(_config_env_routes.router)
app.include_router(_messaging_routes.router)
app.include_router(_messaging_relay_routes.router)
app.include_router(_oauth_routes.router)
app.include_router(_sessions_routes.manage_router)
app.include_router(_library_items_routes.router)
app.include_router(_status_routes.logs_router)
app.include_router(_cron_routes.router)
app.include_router(_mcp_routes.router)
app.include_router(_ops_routes.router)
app.include_router(_transfer_routes.router)
app.include_router(_skills_routes.hub_router)
app.include_router(_profiles_routes.router)
app.include_router(_skills_routes.router)
app.include_router(_tools_routes.router)
app.include_router(_analytics_routes.router)
app.include_router(_chat_ws_routes.router)
app.include_router(_chat_workspaces_routes.router)
app.include_router(_dashboard_ui_routes.router)
app.include_router(_webapp_routes.router)
# The saved-connections proxy checks its surface per request (WebSocket routes take no Request).
app.include_router(_webapp_relay_proxy_routes.router)
app.include_router(_peer_routes.router)
app.include_router(_room_link_routes.router)
app.include_router(_shared_metrics_routes.router)
app.include_router(_delegation_routes.router)
app.include_router(_webapp_access_routes.router, dependencies=[_Depends(_route_on("web_access"))])
app.include_router(_ui_preferences_routes.router, dependencies=[_Depends(_route_on("ui_preferences"))])
app.include_router(_gateway_connections_routes.router, dependencies=[_Depends(_route_on("gateway_connections"))])
app.include_router(_gateway_connections_reach_routes.router, dependencies=[_Depends(_route_on("gateway_connections"))])

# Plugin API routes and the dashboard auth routes (/login, /auth/*, /api/auth/*)
# mount before the SPA catch-all so /{full_path:path} doesn't swallow them. Auth
# routes are always mounted — the gate middleware decides enforcement.
_mount_plugin_api_routes()
from hermes_cli.dashboard_auth.routes import router as _dashboard_auth_router

app.include_router(_dashboard_auth_router)
mount_spa(app)
set_startup_ready(True)


def _no_auth_provider_message(host: str) -> str:
    """Actionable SystemExit text for a gated bind with no registered auth provider.

    Names the exact trigger: on a loopback bind the ONLY trigger is the public URL
    (dashboard.public_url, or webapp.public_url for the gateway's Webapp listener),
    so print the offending URL and the remove-it exit.
    Bundled providers expose ``LAST_SKIP_REASON`` so an installed-but-
    unconfigured provider is not reported as merely "no providers".
    """
    skip_reasons: list[str] = []
    try:
        from plugins.dashboard_auth import nous as _nous_plugin

        if _nous_plugin.LAST_SKIP_REASON:
            skip_reasons.append(f"  • nous: {_nous_plugin.LAST_SKIP_REASON}")
    except Exception:
        pass

    # A listener that declares its own public URL (the gateway's Webapp: webapp.public_url) is
    # gated by that setting, never by dashboard.public_url.
    own_url = getattr(app.state, "listener_public_url", None)
    setting = "dashboard.public_url" if own_url is None else "webapp.public_url"
    if host in _LOOPBACK_HOST_VALUES:
        public_url = own_url or ""
        if own_url is None:
            try:
                from hermes_cli.dashboard_auth.prefix import resolve_public_url

                public_url = resolve_public_url()
            except Exception:
                pass
        gate_reason = (
            f"{setting} is set to "
            f"{public_url or '<a non-loopback URL>'} — an "
            f"operator-declared external URL engages the auth gate "
            f"even on a loopback bind"
        )
        fix_hint = (
            "If this dashboard should be LOCAL-ONLY (no reverse "
            f"proxy), remove {setting} from config.yaml "
            + ("(and unset HERMES_DASHBOARD_PUBLIC_URL) " if own_url is None else "")
            + "to restore the unauthenticated loopback mode.\n"
        )
    else:
        gate_reason = f"the auth gate engages on non-loopback binds ({host})"
        fix_hint = ""

    oauth_hint = (
        "  • OAuth: run `hermes webapp register` (Nous Portal) or "
        "install a DashboardAuthProvider plugin.\n"
        if own_url is not None
        else "  • OAuth: set dashboard.oauth.client_id / HERMES_DASHBOARD_OAUTH_CLIENT_ID "
        "(or run `hermes dashboard register` for the legacy standalone dashboard, or "
        "`hermes webapp register` for the gateway Webapp), or install a "
        "DashboardAuthProvider plugin.\n"
    )
    fix_hint += (
        "Configure an auth provider before exposing the Webapp or dashboard:\n"
        "  • Password: run `hermes webapp password` (stores a password hash "
        "under dashboard.basic_auth in config.yaml).\n"
        + oauth_hint
        + "  • Deployment token: provision HERMES_DASHBOARD_SESSION_TOKEN "
        "(a literal token, or 'file:<path>' naming a secret-manager-decrypted "
        "token file) — the bundled session-token provider then authorizes "
        "bearer REST + /api/ws ?token= for token-mode clients such as the "
        "Desktop's remote-gateway 'Session token' field.\n"
        "There is no unauthenticated public-dashboard option. For "
        f"local-only use, bind 127.0.0.1 and leave {setting} "
        "unset; a configured external public URL requires auth even "
        "when a local reverse proxy reaches a loopback backend."
    )
    # Credentials exist but the bundled provider is disabled (#54489). Basic
    # auth needs a username AND a credential; a half-configured block is silent.
    try:
        from hermes_cli.config import load_config as _load_cfg
        from hermes_cli.plugins_cmd import _BASIC_AUTH_PLUGIN_KEYS

        cfg = _load_cfg()
        ba = (cfg.get("dashboard") or {}).get("basic_auth") or {}
        disabled = (cfg.get("plugins") or {}).get("disabled") or []
        has_creds = bool(ba.get("username")) and bool(ba.get("password_hash") or ba.get("password"))
        if has_creds and (set(disabled) & _BASIC_AUTH_PLUGIN_KEYS):
            fix_hint = (
                "The 'basic' dashboard-auth plugin is in "
                "plugins.disabled but dashboard.basic_auth is "
                "configured.\n"
                "Remove 'basic' from plugins.disabled (or run "
                "`hermes plugins enable basic`), then restart the "
                "dashboard.\n\n"
            ) + fix_hint
    except Exception:
        pass
    msg = (
        f"Refusing to bind dashboard to {host} — {gate_reason}, "
        f"but no auth providers are registered.\n\n"
    )
    if skip_reasons:
        msg += "Bundled providers reported these issues:\n" + "\n".join(skip_reasons) + "\n\n"
    return msg + fix_hint


_UNFINISHED_PLUGIN_LOAD_GAP = "plugin loading has not finished in this process"
_SECRET_BOOT_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0, 15.0, 30.0, 60.0)
_SECRET_BOOT_RETRY_STOP_EVENT: Optional[threading.Event] = None


def _wait_interruptible(seconds: float, stop_event: Optional[threading.Event] = None) -> bool:
    """Wait up to *seconds*, returning ``True`` immediately if *stop_event* or ``SIGINT``/``SIGTERM`` fires."""
    import signal

    ev = stop_event if stop_event is not None else threading.Event()
    if ev.is_set():
        return True
    timeout = max(0.0, float(seconds))
    saved_handlers: list[tuple[int, Any]] = []
    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                prev = signal.getsignal(sig)
            except (ValueError, OSError):
                continue
            if prev == signal.SIG_IGN:
                continue

            def _make_handler(prior):
                def _on_signal(signum, frame):
                    ev.set()
                    if callable(prior):
                        prior(signum, frame)

                return _on_signal

            try:
                signal.signal(sig, _make_handler(prev))
                saved_handlers.append((sig, prev))
            except (ValueError, OSError):
                continue
    try:
        deadline = time.monotonic() + timeout
        while True:
            if ev.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return ev.is_set()
            if ev.wait(timeout=min(remaining, 0.05)):
                return True
    finally:
        for sig, prev in reversed(saved_handlers):
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass


def _sign_in_plugin_load_gaps() -> list[str]:
    """Why a sign-in provider may be missing for a reason a restart can clear: each failed load of a plugin
    that could register one (any non-bundled plugin; bundled ones only under ``dashboard_auth/``), or
    plugin loading not finished in this process. Empty when the registry is the configuration's verdict.
    Transient external secret-source boot races are tracked separately via ``secret_source_health``."""
    from agent.redact import redact_sensitive_text
    from hermes_cli.plugins import failed_plugin_loads_nowait
    from hermes_cli.plugins_manifest import manifest_key

    failed = failed_plugin_loads_nowait()
    if failed is None:
        return [_UNFINISHED_PLUGIN_LOAD_GAP]
    return [redact_sensitive_text(f"{p.manifest.name} failed to load: {p.error or '(no error message)'}",
                                  force=True, redact_url_credentials=True)
            for p in failed
            if p.manifest.source != "bundled" or manifest_key(p.manifest).startswith("dashboard_auth/")]


def _retry_transient_secret_boot_race(process_home) -> None:
    """Retry transient external secret-source failures under the shared per-home re-entrancy guard."""
    from agent.secret_sources.registry import list_plugin_sources
    from hermes_cli import secret_source_health
    from hermes_cli.dashboard_auth import list_providers
    from hermes_cli.env_loader import load_hermes_dotenv, reset_secret_source_cache
    from hermes_cli.plugins import discover_plugins

    delays = tuple(_SECRET_BOOT_RETRY_DELAYS)
    if not delays or secret_source_health.is_secret_boot_retry_active(process_home):
        return
    stop_ev = _SECRET_BOOT_RETRY_STOP_EVENT
    with secret_source_health.secret_boot_retry_active(process_home):
        for attempt, delay in enumerate(delays, start=1):
            transient = secret_source_health.transient_failed_sources(process_home)
            if not transient:
                break
            _log.warning(
                "Transient external secret-source failure (%s) left dashboard without auth providers; "
                "retrying in %.1fs (attempt %d/%d).",
                ", ".join(f"{src}:{kind}" for src, kind in sorted(transient.items())),
                float(delay),
                attempt,
                len(delays),
            )
            if _wait_interruptible(delay, stop_ev):
                _log.info("Interrupted transient secret-source boot-race retry during backoff sleep.")
                break
            plugin_source_names = {getattr(s, "name", "") for s in list_plugin_sources()}
            if any(src in plugin_source_names for src in transient):
                # PluginManager._refresh_secret_sources_after_discovery() already resets and re-pulls
                # enabled plugin secret sources and reconciles dashboard-auth providers in 1 fetch pass.
                discover_plugins(force=True)
            else:
                reset_secret_source_cache(process_home)
                load_hermes_dotenv(hermes_home=process_home)
                discover_plugins(force=True)
            if list_providers():
                return
            gaps = _sign_in_plugin_load_gaps()
            if any(g != _UNFINISHED_PLUGIN_LOAD_GAP for g in gaps):
                break
            if not secret_source_health.transient_failed_sources(process_home):
                break


def _configure_auth_gate(
    host: str,
    allow_public: bool,
    ssh_session_token: Optional[str],
    ssh_owner_nonce: Optional[str],
) -> None:
    """Resolve the trusted public hosts + auth-gate flag onto ``app.state``.

    Fails closed (``SystemExit`` with an actionable message) when the gate
    engages but no dashboard auth provider is registered.
    """
    # dashboard.public_url is also the exact Host/Origin trust declaration for
    # reverse-proxy deployments; resolved once so middleware never reloads
    # config. A non-loopback public hostname engages the gate even on a loopback
    # backend, else the SPA's local session token becomes remotely reachable.
    # A listener that declares its own public URL (``listener_public_url``: the
    # gateway's, from webapp.public_url) is judged by that one instead.
    own_url = getattr(app.state, "listener_public_url", None)
    app.state.trusted_public_hosts = (
        _dashboard_public_hosts() if own_url is None else public_url_hosts(own_url))
    app.state.trusted_public_origins = (  # its exact loopback origin: a proxy on another local port
        _dashboard_public_origins() if own_url is None else public_url_origins(own_url))
    # auth_required drives middleware, SPA-token injection, WS auth, the
    # startup refusal, the gate-on banner and uvicorn proxy_headers.
    if own_url is None and _desktop_loopback_auth_exempt(host, ssh_session_token, ssh_owner_nonce):
        # public_url describes the operator's PUBLIC deployment, not this
        # Desktop-owned loopback backend (#96490), which authenticates with the
        # per-spawn session token the ticket-only gate would refuse.
        app.state.auth_required = should_require_auth(host)
        _log.info(
            "Desktop-owned loopback backend: dashboard.public_url does not "
            "engage the ticket gate for this process; the public deployment "
            "keeps its own gate.",
        )
    else:
        app.state.auth_required = should_require_dashboard_auth(host, app.state.trusted_public_hosts)

    # ``--insecure`` no longer disables the gate (June 2026 hermes-0day
    # hardening); warn that it is a no-op rather than silently ignore it.
    if allow_public and host not in _LOOPBACK_HOST_VALUES:
        _log.warning(
            "--insecure no longer bypasses dashboard authentication. A "
            "non-loopback bind (%s) now ALWAYS requires an auth provider "
            "(OAuth or the bundled password provider). Configure one — see "
            "below — or bind to 127.0.0.1 and reach it over an SSH tunnel / "
            "Tailscale.", host,
        )

    if app.state.auth_required:
        # No escape hatch serves a gated dashboard without a provider.
        from hermes_cli import secret_source_health
        from hermes_cli.dashboard_auth import list_providers
        from hermes_cli.dashboard_auth.registry import list_provider_entries
        from hermes_constants import get_hermes_home

        if not list_providers():
            process_home = get_hermes_home()
            gaps = _sign_in_plugin_load_gaps()
            real_plugin_errors = [g for g in gaps if g != _UNFINISHED_PLUGIN_LOAD_GAP]
            transient = secret_source_health.transient_failed_sources(process_home)
            if transient and not real_plugin_errors:
                _retry_transient_secret_boot_race(process_home)
            if not list_providers():
                gaps = _sign_in_plugin_load_gaps()
                real_plugin_errors = [g for g in gaps if g != _UNFINISHED_PLUGIN_LOAD_GAP]
                transient = secret_source_health.transient_failed_sources(process_home)
                message = _no_auth_provider_message(host)
                if real_plugin_errors:
                    message += "\n\nA restart may register a provider:\n" + "\n".join(f"  • {gap}" for gap in gaps)
                    raise DashboardAuthRefusal(message, retryable=True)
                if transient:
                    from gateway.restart import GATEWAY_SERVICE_RESTART_EXIT_CODE

                    transient_desc = ", ".join(f"{src} ({kind})" for src, kind in sorted(transient.items()))
                    message += (
                        f"\n\nTransient external secret-source outage ({transient_desc}) prevented auth provider "
                        f"registration; exiting {GATEWAY_SERVICE_RESTART_EXIT_CODE} (EX_TEMPFAIL) for service retry."
                    )
                    raise DashboardAuthRefusal(
                        message,
                        retryable=True,
                        exit_code=GATEWAY_SERVICE_RESTART_EXIT_CODE,
                    )
                if gaps:
                    message += "\n\nA restart may register a provider:\n" + "\n".join(f"  • {gap}" for gap in gaps)
                raise DashboardAuthRefusal(message, retryable=bool(gaps))
        _log.info(
            "Dashboard binding to %s with auth gate enabled. Providers: %s",
            host,
            ", ".join(entry.name for entry in list_provider_entries()),
        )
        from hermes_cli.dashboard_auth.single_owner import multi_account_providers, multi_account_warning
        if multi_account := multi_account_providers():
            _log.warning("%s", multi_account_warning(multi_account))


def _build_uvicorn_server(host: str, port: int, *, ssh_isolated: bool = False, external_supervisor: bool = False):
    """Build the uvicorn ``Config`` + ``Server`` for this bind (reads ``app.state.auth_required``).

    uvicorn.Server is driven directly (not uvicorn.run) so startup is split from
    the main loop: after startup() the socket is bound and held by uvicorn, so the
    OS-assigned port can be read with no pre-bind-then-close TOCTOU. Explicit
    taken ports are caught by the #93608 preflight probe; uvicorn's own bind
    error stays the fallback for races.
    """
    import uvicorn

    # WS keepalive ping runs ON the agent event loop; a GIL-holding worker call
    # can starve it for minutes, so uvicorn misses the pong and drops a healthy
    # local socket (#53773/#48445/#50005). The ping only detects half-open
    # connections (proxy 524, dropped tunnels), impossible on loopback where a
    # dead client sends a real FIN/RST -> WebSocketDisconnect. So: no ping on
    # loopback; non-loopback sits behind a Cloudflare Tunnel (~100s idle) and
    # keeps a config-driven cadence (dashboard.ws_ping_interval/_timeout,
    # #79635) defaulting to 20/20, failed only after two consecutive missed
    # pongs while that detection still lands under the tunnel idle cap
    # (#165247); an explicit null/0 turns it off for a local-only 0.0.0.0 bind
    # (#88617). Both rules live in web_server_keepalive, shared with
    # web_server_lifecycle.build_listener_server.
    from hermes_cli.web_server_keepalive import listener_ws_ping, listener_ws_protocol

    _is_loopback = host in _LOOPBACK_HOST_VALUES
    try:
        _dash_cfg = load_config().get("dashboard") or {}
    except Exception:
        _dash_cfg = {}
    from tui_gateway import event_replay
    event_replay.configure(coalesce_deltas=_dash_cfg.get("replay_coalesce_deltas") is not False)

    # A Desktop-owned SSH-isolated backend is loopback on the SERVER, but the client sits at the far
    # end of a tunnel: the local socket stays healthy while the laptop sleeps, so only a slow WS ping
    # notices the half-open tunnel (#101626). Its client count is tracked at the ASGI boundary so
    # the idle watchdog can retire the backend once nothing is connected.
    served_app = app
    ping_interval, ping_timeout = listener_ws_ping(host, _dash_cfg)
    if ssh_isolated:
        from hermes_cli.web_server_idle_exit import (
            TUNNEL_WS_PING_INTERVAL_S, TUNNEL_WS_PING_TIMEOUT_S, IdleClientTracker, wrap_asgi_with_ws_tracking)
        app.state.ssh_isolated_clients = IdleClientTracker()
        served_app = wrap_asgi_with_ws_tracking(app, app.state.ssh_isolated_clients)
        ping_interval, ping_timeout = TUNNEL_WS_PING_INTERVAL_S, TUNNEL_WS_PING_TIMEOUT_S
    if external_supervisor:
        # The dependency-generation watchdog never retires the dashboard under an open connection.
        from hermes_cli.web_server_idle_exit import IdleClientTracker, wrap_asgi_with_ws_tracking
        app.state.live_sockets = IdleClientTracker()
        served_app = wrap_asgi_with_ws_tracking(served_app, app.state.live_sockets)

    # Imported here: a gateway updated in place mounts this module beside the lifecycle module it loaded at
    # boot, from before this name existed, and it never calls this function.
    from hermes_cli.web_server_lifecycle import hsts_app

    _uvicorn_console_logging()  # log_config=None: uvicorn's dictConfig would close every live handler
    config = uvicorn.Config(
        hsts_app(served_app, _dash_cfg), host=host, port=port, log_level="warning", log_config=None,
        # Off by default so _ws_client_is_allowed sees the real peer, not
        # X-Forwarded-For. Gated mode runs behind a TLS terminator and needs
        # X-Forwarded-Proto for cookie Secure flags.
        proxy_headers=bool(app.state.auth_required),
        # Loopback-only unless the operator trusts a bounded upstream proxy, so
        # spoofed X-Forwarded-* from arbitrary callers is never honoured.
        forwarded_allow_ips=_dashboard_forwarded_allow_ips(_dash_cfg),
        # Two-strike policy (web_server_keepalive): fails a non-ponging peer only after two
        # consecutive missed cycles when that still detects inside the tunnel idle cap; uvicorn's
        # own transport otherwise (pings off; the SSH-tunnel 60/600 cycle already owns its
        # budget). Either way the drain guard aborts a peer that stopped reading.
        ws=listener_ws_protocol((ping_interval, ping_timeout)),
        ws_ping_interval=ping_interval,
        ws_ping_timeout=ping_timeout,
        # Per-frame zlib on the loop buys nothing for a local client (build_listener_server); a peer
        # behind a tunnel (SSH-isolated backend, public gate) keeps it.
        ws_per_message_deflate=ssh_isolated or not _is_loopback or bool(app.state.auth_required),
        ws_max_size=_DESKTOP_ATTACHMENT_WS_MAX_BYTES,
        # Desktop sends a single SIGTERM and escalates to SIGKILL ~5s later;
        # uvicorn's default (None) waits on lingering ASGI tasks forever, so a
        # mid-turn request orphans the backend past that budget (#76244). 3s
        # leaves room for lifespan shutdown + cron_stop before the kill.
        timeout_graceful_shutdown=3,
    )
    from hermes_cli.web_server_idle_loop import quiet_when_idle
    return config, quiet_when_idle(uvicorn.Server(config))


def _best_effort(what: str, fn) -> None:
    """Run a best-effort startup step; any failure (import included) is a debug line."""
    try:
        fn()
    except Exception as exc:
        _log.debug("%s skipped: %s", what, exc)


def _reclaim_host_from_orphaned_owner(role: str) -> bool:
    """True when the conflicting host owner was reaped/cleared and the claim is worth retrying.

    HELD_BY_OTHER helper for #121964. A stale record with no live owner is retracted via
    ``discard_dead_record`` (which only removes provably-gone owners); a live owner is reaped
    only when the spawn ledger proves it is a dead session's orphan. Anything else returns
    False and the caller stays observe-only. Never raises.
    """
    from gateway import host_rendezvous as hr
    from hermes_cli.process_identity import reap_orphaned_backend_owner

    try:
        owner = hr.read_record(role)
    except Exception:
        return False
    if owner is None:
        try:
            return bool(hr.discard_dead_record(role))
        except Exception:
            return False
    if owner.pid == os.getpid():
        return False  # never reap our own incarnation on a re-entrant claim
    try:
        if reap_orphaned_backend_owner(owner.pid, owner.create_time) is None:
            return False
    except Exception:
        return False
    try:
        hr.discard_dead_record(role)
    except Exception:
        pass
    return True


def _publish_host_rendezvous(host: str, port: int) -> None:
    """Publish this backend's host record: ``ROLE_SERVE`` for the machine-level owner,
    ``ROLE_DESKTOP_SERVE`` for a Desktop-owned child."""
    # Desktop-spawned backends (flag + per-spawn credential; the bare flag is inherited by every
    # Desktop shell) are loopback, random-port and per-profile. Recording one as the HOST owner
    # made a later independently supervised `dashboard --host 0.0.0.0 --port N` refuse behind
    # the private child on every restart (#119824): the attach/refuse ladder reads ROLE_SERVE
    # only. They still publish under their own role so `hermes plugins install` from a terminal
    # can reach the backend hosting the open chats on a Desktop-only box (#119644).
    from gateway import host_rendezvous as hr

    desktop_child = is_desktop_owned_backend()
    role = hr.ROLE_DESKTOP_SERVE if desktop_child else hr.ROLE_SERVE

    outcome, error = hr.claim_host_lock(role)
    if outcome is hr.HostLockOutcome.COULD_NOT_OPEN:
        _log.warning(
            "Host backend lock could not be opened (%s); this backend is not discoverable. "
            "This is NOT another backend holding it.", error)
        return
    if outcome is hr.HostLockOutcome.HELD_BY_OTHER and not desktop_child:
        # A prior backend whose session died (dead spawner, PID re-parented to init) is still
        # alive, so it still holds the flock and its record passes every staleness check: the
        # pre-#121964 code returned observe-only here forever, and every attach retried against
        # the same orphan. Reap exactly that corpse and re-claim instead.
        if _reclaim_host_from_orphaned_owner(role):
            outcome, error = hr.claim_host_lock(role)
    if outcome is hr.HostLockOutcome.HELD_BY_OTHER:
        owner = hr.read_record(role)
        if desktop_child:
            # A second pool child is Desktop's own topology, not a conflict.
            _log.debug("another Desktop backend holds the %s record (%s)", role,
                       hr.describe(owner) if owner else "owner unknown")
            return
        _log.warning(
            "Another backend already owns this host (%s); this one bound anyway "
            "(observe-only). Multiplex-only expects exactly one backend per host.",
            hr.describe(owner) if owner else "owner unknown",
        )
        return
    app.state.host_role = role
    hr.publish_record(
        role,
        host=host,
        port=port,
        profiles=hr.served_profiles(),
        # The live session token, so an attaching client of the same OS user can
        # authenticate even when the backend is gated and `GET /` withholds it.
        token=_SESSION_TOKEN,
    )
    # SIGTERM included: it is the normal stop, and it does not run atexit here.
    hr.cleanup_on_exit(role)


def _arm_code_skew_watchdog(server, *, headless: bool) -> None:
    """Arm code-skew retirement for SSH/Desktop backends or standalone supervised dashboards."""
    from hermes_cli.web_server_skew_exit import (
        DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE,
        STANDALONE_SKEW_POLL_S,
        is_supervised_dashboard_env,
        start_code_skew_watchdog,
    )

    if getattr(app.state, "ssh_isolated_clients", None) is not None or is_desktop_owned_backend():
        # The host's updater never restarts this backend (SSH-isolated: only the remote Desktop
        # client holds its token and owner nonce, #91668/#101626; Desktop-owned local serve:
        # the updater defers to the app's ledger-verified restart and the backend otherwise
        # outlives the handoff, #99859), so it retires itself (between turns) when the install
        # moves on. The retirement fence closes admission process-wide before the exit, so a
        # connected Desktop just sees its next request reconnect-respawn the backend on new code.
        start_code_skew_watchdog(server)
    elif is_supervised_dashboard_env() and not headless:
        def _mark_skew_exit() -> None:
            app.state.exit_code = DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE

        start_code_skew_watchdog(
            server,
            standalone=True,
            poll_s=STANDALONE_SKEW_POLL_S,
            on_committed=_mark_skew_exit,
        )


def _maybe_raise_supervised_skew_exit() -> None:
    """Authoritative post-Uvicorn exit-75 bridge for standalone supervised dashboards."""
    from hermes_cli.web_server_skew_exit import (
        DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE,
        is_supervised_dashboard_env,
    )

    if (
        getattr(app.state, "exit_code", None) == DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE
        and is_supervised_dashboard_env()
        and not is_desktop_owned_backend()
        and getattr(app.state, "ssh_isolated_clients", None) is None
    ):
        raise SystemExit(DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE)


def _on_server_started(
    server,
    *,
    host: str,
    port: int,
    headless: bool,
    isolated: bool,
    open_browser: bool,
    initial_profile: str,
    start_mcp_discovery_after_bind: bool,
    ssh_lock_path: Optional[Path] = None,
    external_supervisor: bool = False,
) -> None:
    """Post-bind arming on the serving loop right after ``server.startup()``.

    Reap prior corpses, parent-death watchdog, process identity, READY
    announcement, browser open, deferred MCP discovery, loop-noise filter,
    loop heartbeat.
    """
    # Clear corpses from a previous unclean Desktop exit (crash/SIGKILL/update
    # handoff leaves an orphaned backend + its MCP subtree) before stacking a
    # new tree (EMFILE / missing tabs). The watchdog only protects *this*
    # process going forward.
    def _reap_desktop_serves() -> None:
        from hermes_cli.dashboard_procs import _reap_orphaned_desktop_local_serves

        _reap_orphaned_desktop_local_serves()

    def _reap_mcp_helpers() -> None:
        from hermes_cli.process_identity import reap_orphaned_mcp_helpers

        reap_orphaned_mcp_helpers()

    if is_desktop_owned_backend():
        _best_effort("orphan desktop-local serve reap", _reap_desktop_serves)
    # Same sweep for stdio MCP helpers (#61514): positive identity only (spawn
    # ledger + spawner provably dead); anything alive or unprovable is untouched.
    _best_effort("orphan MCP helper reap", _reap_mcp_helpers)

    # No-op for standalone `hermes serve` (no HERMES_PARENT_PID).
    _start_parent_death_watchdog()
    # SSH-isolated backends are detached from any parent on purpose (#91668); their liveness signal
    # is "does a client still hold a WebSocket" (#101626).
    if getattr(app.state, "ssh_isolated_clients", None) is not None:
        from hermes_cli.web_server_idle_exit import DEFAULT_IDLE_GRACE_S, start_idle_watchdog
        try:
            grace = float((load_config().get("dashboard") or {}).get("ssh_isolated_idle_grace_s", DEFAULT_IDLE_GRACE_S))
        except (TypeError, ValueError):
            grace = DEFAULT_IDLE_GRACE_S
        start_idle_watchdog(server, app.state.ssh_isolated_clients, grace_s=grace)
    _arm_code_skew_watchdog(server, headless=headless)
    if getattr(app.state, "ssh_isolated_clients", None) is not None and ssh_lock_path and _SSH_OWNER_NONCE:
        # A reconnect that cannot prove this pid is its own drops the lock without signalling us
        # and spawns a new nonce (#132034); retire (between turns) once the lock names that spawn.
        from hermes_cli.web_server_owner_exit import start_owner_watchdog

        start_owner_watchdog(server, lock_path=ssh_lock_path, nonce=_SSH_OWNER_NONCE)
    if external_supervisor:
        # s6 restarts the container dashboard on exit: retire (between sessions) once it pins a
        # dependency generation the install has replaced, so the restart boots the selected one.
        from hermes_cli.web_server_generation_exit import start_generation_watchdog

        start_generation_watchdog(server, project_root=PROJECT_ROOT)

    actual_port = _read_bound_port(server, fallback=port)
    app.state.bound_port = actual_port
    # Published by /api/host/identity: an attaching `hermes dashboard` must never be routed to a
    # headless backend (a URL with no UI behind it).
    app.state.serves_spa = not headless

    # Positive process identity in the machine spawn ledger (+ Windows
    # kill-on-close job). Registered AFTER the bind so the entry carries the
    # ACTUAL port — what lets `hermes update` relaunch a manually-started serve
    # on its real endpoint (#63206).
    def _register_identity() -> None:
        from hermes_cli.process_identity import attach_self_to_kill_on_close_job, register_self

        register_self(
            "serve" if headless else "dashboard",
            detail={"host": host, "port": actual_port, "profile": initial_profile or "", "isolated": isolated},
        )
        attach_self_to_kill_on_close_job()

    _best_effort("process-identity registration", _register_identity)

    # Host rendezvous (multiplex-only): the host lock + record that let a SECOND `hermes serve`
    # for any profile find this process and attach instead of binding a second port. Published
    # after the bind so the record carries the real port, and beside — not instead of — the
    # spawn-ledger entry above, which Desktop's attach ladder reads.
    _best_effort("host rendezvous publish", lambda: _publish_host_rendezvous(host, actual_port))

    _write_dashboard_ready_file(actual_port)
    # Port-discovery sentinel parsed by the Desktop spawn. Written to fd 1:
    # tui_gateway.server redirects sys.stdout to stderr at import, and the
    # Desktop watches child.stdout (#96282). A headless `serve` announces the
    # neutral token FIRST and the legacy HERMES_DASHBOARD_READY one after it:
    # a packaged Desktop artifact whose parser predates the neutral token
    # (#60772) still matches the legacy sentinel, while current parsers match
    # either. The legacy `dashboard` backend keeps its own single token.
    if headless:
        _write_machine_sentinel_line(f"HERMES_BACKEND_READY port={actual_port}")
        _write_machine_sentinel_line(f"HERMES_DASHBOARD_READY port={actual_port}")
    else:
        _write_machine_sentinel_line(f"HERMES_DASHBOARD_READY port={actual_port}")
    if headless:
        # Auth-gated JSON-RPC/WS only — announce the bind, not a URL. flush:
        # a piped stdout otherwise surfaces this minutes after the sentinel.
        print(f"  Hermes backend listening on {host}:{actual_port}", flush=True)
    else:
        from hermes_cli.url_utils import format_url_host

        print(f"  Hermes Web UI → http://{format_url_host(host)}:{actual_port}")
    from hermes_cli.subcommands.dashboard import print_deprecation_notice  # after the sentinel: it stays line 1
    print_deprecation_notice(headless=headless, isolated=isolated)
    if not headless and private_launch(app.state):
        _announce_launch_link(app.state, host, actual_port, open_browser, initial_profile)
    else:
        _maybe_open_browser(host, actual_port, open_browser, initial_profile)

    if start_mcp_discovery_after_bind:
        # Desktop `serve`: the ~350ms `mcp` SDK import holds the GIL while the
        # renderer does its WS handshake + first hydration reads, so arm it one
        # second later when the shell is painted and idle. An agent build inside
        # that second fires the deferred start itself (wait_for_mcp_discovery).
        try:
            from hermes_cli.mcp_startup import defer_background_mcp_discovery

            defer_background_mcp_discovery(
                logger=_log,
                thread_name="dashboard-mcp-discovery",
                delay=_DESKTOP_MCP_DISCOVERY_DELAY_S,
            )
        except Exception:
            _log.debug("Deferred MCP discovery arm failed", exc_info=True)

    # Collapse the peer-hangup teardown flood (#50005): 50+ identical WinError
    # 10054 tracebacks per Desktop disconnect become one debug line.
    def _install_noise_filter() -> None:
        from tui_gateway.loop_noise import install_loop_noise_filter

        install_loop_noise_filter(asyncio.get_running_loop())

    _best_effort("loop noise filter install", _install_noise_filter)

    # Loop heartbeat watchdog (CF-1): a 2s call_later tick whose drift equals
    # any GIL stall, so a stalled-loop WS drop is diagnosable from the log.
    # call_later (not a task) dies with the loop — nothing to cancel.
    from tui_gateway.ws import install_loop_lag_monitor

    install_loop_lag_monitor(
        asyncio.get_running_loop(),
        logger=_log,
        interval_s=2.0,
        stall_threshold_s=5.0,
    )
    set_startup_ready(True)


def _windows_serve_loop_factory(config):
    """Loop factory for serve on Windows: always a selector loop.

    uvicorn 0.41's ``asyncio_loop_factory`` returns ProactorEventLoop on
    win32, on which uvicorn's socket stack binds-but-never-accepts (READY
    prints, then WinError 10014 accept failures, exit 1, desktop
    ECONNREFUSED — #120164, regression of #50641). A factory that already
    yields selector loops (older uvicorn, explicit ``--loop``) passes through.
    """
    factory = config.get_loop_factory()
    if factory is None or factory is asyncio.ProactorEventLoop:  # type: ignore[attr-defined]
        return asyncio.SelectorEventLoop
    return factory


def _run_serve(serve, config, host: str, port: int, *, headless: Optional[bool] = None) -> None:
    """Drive ``serve()`` on the loop uvicorn expects.

    POSIX keeps ``asyncio.run`` (already a SelectorEventLoop / uvloop). On
    Windows ``asyncio.run`` defaults to a ProactorEventLoop, on which uvicorn
    binds a socket that never accepts (#50641), so mirror uvicorn's own runner +
    loop factory there (hand-installed selector policy for uvicorn < 0.36).
    Ctrl+C -> clean return; probe-to-bind port race -> sentinel + exit code.
    """
    runner = asyncio.run
    runner_kwargs: dict = {}
    if sys.platform == "win32":
        # Resolved FIRST; the serve call is outside this try so genuine
        # serve-time errors (port in use) propagate instead of double-running.
        try:
            from uvicorn._compat import asyncio_run as runner

            runner_kwargs = {"loop_factory": _windows_serve_loop_factory(config)}
        except Exception:
            runner = asyncio.run
            runner_kwargs = {}
            try:
                asyncio.set_event_loop_policy(
                    asyncio.WindowsSelectorEventLoopPolicy()  # type: ignore[attr-defined]
                )
            except Exception:
                pass

    # ``capture_signals()`` re-raises the captured signal after graceful
    # shutdown; console Ctrl+C lands as KeyboardInterrupt = clean exit.
    # (Re-raised SIGTERM/SIGBREAK keep their terminate disposition.)
    try:
        runner(serve(), **runner_kwargs)
    except KeyboardInterrupt:
        return
    except SystemExit as exc:
        # Probe-to-bind race (#93608): uvicorn's bind_socket() exits 1 — re-check
        # and translate a confirmed conflict into the sentinel + distinct code.
        if exc.code == 1 and _port_bind_conflict(host, port):
            raise SystemExit(_report_port_in_use(host, port, headless=headless)) from None
        raise
    _maybe_raise_supervised_skew_exit()


def start_server(*args, **kwargs):
    """Run the dashboard/serve backend; no lazy install may prompt on an inherited TTY (#125607)."""
    from pm.extras import suppress_interactive_install_prompts
    with suppress_interactive_install_prompts():
        return _start_server_runtime(*args, **kwargs)


def _start_server_runtime(
    host: str = "127.0.0.1",
    port: int = 9119,
    open_browser: bool = True,
    allow_public: bool = False,
    initial_profile: str = "",
    headless: bool = False,
    isolated: bool = False,
    ssh_session_token: Optional[str] = None,
    ssh_owner_nonce: Optional[str] = None,
    start_mcp_discovery_after_bind: bool = False,
    ssh_lock_path: Optional[Path] = None,
    external_supervisor: bool = False,
):
    """Start the web UI server.

    ``initial_profile`` is appended to the auto-opened URL as ``?profile=<name>``
    (profile alias ``<profile> dashboard``). ``headless`` is the ``serve`` path:
    JSON-RPC/WS backend, no UI build, no SPA mount (``HERMES_SERVE_HEADLESS``).
    ``isolated`` (``--isolated``) is recorded in the spawn ledger so attach-first
    discovery never adopts this process.
    ``ssh_session_token``/``ssh_owner_nonce`` are process-local Desktop SSH
    bootstrap state, never persisted or exported to children; ``ssh_lock_path`` is the
    Desktop's ``backend.lock.json`` for that ownership slot (supersession watchdog).
    ``external_supervisor`` (``--external-supervisor``): a supervisor restarts this process when
    it exits, so it may retire itself to release a superseded dependency generation.
    ``start_mcp_discovery_after_bind`` (Desktop ``serve``) defers MCP discovery
    until the ready sentinel is written so its SDK import can't hold the GIL
    against the pre-bind path.
    """
    set_startup_ready(False)
    from hermes_cli.update_proxy_env import restore_user_proxy_env
    restore_user_proxy_env()  # a backend an update replayed keeps the user's proxy env, not the update's
    _apply_ssh_session_token(ssh_session_token or "")
    _apply_ssh_owner_nonce(ssh_owner_nonce)

    # Dashboard-mode starts don't route through main.py's `serve` path, which
    # applies the same RLIMIT_NOFILE floor (policy in resource_limits, #81547).
    from hermes_cli.resource_limits import apply_nofile_soft_limit

    apply_nofile_soft_limit()

    import uvicorn

    try:
        from hermes_cli.nous_auth_keepalive import start_nous_auth_keepalive

        start_nous_auth_keepalive()
    except Exception as exc:
        _log.debug("Nous auth keepalive did not start: %s", exc)

    _configure_auth_gate(host, allow_public, ssh_session_token, ssh_owner_nonce)

    # host_header_middleware validates Host against this (DNS rebinding,
    # GHSA-ppp5-vxwm-4cf7).
    app.state.bound_host = host
    # Only the gateway's Webapp listener binds a loopback socket beside a specific address.
    app.state.loopback_companion = None
    # The SPA bootstrap reads this so profile-less deep links (/chat?resume=<id>) inherit the
    # launcher's preselected profile instead of silently running in the launch scope (#73085).
    app.state.initial_profile = str(initial_profile or "")
    if headless:  # the JSON-RPC/WS backend: none of the browser surface's handoff routes
        app.state.ui_surface = "serve"
    # Before multi-profile activation can mirror a turn's profile into HERMES_HOME.
    from hermes_cli.isolated_scope import record_launch_scope
    record_launch_scope(isolated=isolated, desktop_owned=is_desktop_owned_backend())

    config, server = _build_uvicorn_server(host, port, ssh_isolated=bool(ssh_session_token),
                                           external_supervisor=external_supervisor)
    app.state.uvicorn_server = server
    app.state.exit_code = None

    # Flush-on-kill guard (#94724): chaining SIGTERM/SIGINT handlers persist
    # in-memory transcripts to state.db before shutdown. Installed BEFORE
    # uvicorn's capture_signals() so uvicorn re-raises into them as the
    # "original" handlers — kills outside the serve window are covered too.
    try:
        from tui_gateway.session_reaper import install_exit_flush_signal_handlers

        install_exit_flush_signal_handlers()
    except Exception as exc:
        _log.debug("exit-flush signal handlers not installed: %s", exc)

    # #93608: uvicorn's bind_socket() would exit 1 with a bare ERROR line,
    # indistinguishable from "backend broken". Probe first so a conflict
    # surfaces as the BACKEND_PORT_IN_USE sentinel + distinct exit code.
    # ``--port 0`` is skipped by the probe.
    if _port_bind_conflict(host, port):
        raise SystemExit(_report_port_in_use(host, port, headless=headless))

    # LAST boot step, deliberately. One host process serves every profile and this one can be asked
    # for any of them via ``?profile=``, so the decision is made here instead of on the first such
    # request — activation is one-way, and everything the backend had already done by then
    # (idle-reaper flushes, hosted rooms, cron) stayed on single-profile assumptions. It runs after
    # the keepalive / auth gate / uvicorn build because activation FREEZES ``os.environ`` as the
    # launch profile's credentials, and that snapshot is the only source for launch keys with no
    # ``.env`` to rebuild from (systemd ``Environment=``, ``op run``, Compose): anything injected or
    # rotated by a later boot step would otherwise be invisible for the process lifetime. No-op on a
    # single-profile host; `gateway.multiplex_profiles: false` is retired and no longer skips it.
    try:
        from tui_gateway.launch_profile_policy import activate_multi_profile_hosting_eagerly

        activate_multi_profile_hosting_eagerly()
    except Exception:
        _log.warning("eager multi-profile activation failed", exc_info=True)

    async def _serve():
        # startup split from main_loop so the bound (ephemeral) port is readable.
        if not config.loaded:
            config.load()
        server.lifespan = config.lifespan_class(config)
        with server.capture_signals():
            await server.startup()
            if server.should_exit:
                return

            _on_server_started(
                server,
                host=host,
                port=port,
                headless=headless,
                isolated=isolated,
                open_browser=open_browser,
                initial_profile=initial_profile,
                start_mcp_discovery_after_bind=start_mcp_discovery_after_bind,
                ssh_lock_path=ssh_lock_path,
                external_supervisor=external_supervisor,
            )
            if headless:
                from hermes_cli.observability.shared_metrics_startup import record_process_ready
                record_process_ready("serve_boot", background=True)

            await server.main_loop()
            if server.started:
                await server.shutdown()

    try:
        _run_serve(_serve, config, host, port, headless=headless)
    finally:
        app.state.uvicorn_server = None
        app.state.exit_code = None
