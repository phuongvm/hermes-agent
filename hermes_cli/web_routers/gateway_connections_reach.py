"""OAuth sign-in and SSH reach for the Webapp's saved gateway connections.

Beside ``/api/gateway-connections`` (lane store's router), on the same surface and behind the same
sign-in gate:

- ``GET|DELETE /api/gateway-connections/{id}/oauth``: sign-in status (never a token) / sign out;
- ``POST /api/gateway-connections/{id}/oauth/start``: the remote's authorize URL for the browser
  to open; its redirect comes back to ``/webapp/gateway-connections/oauth/callback`` here;
- ``POST /api/gateway-connections/{id}/oauth/complete {url}``: finish from a pasted redirect
  address (the browser was on another machine, so the redirect reached that machine's loopback);
- ``GET|POST|DELETE /api/gateway-connections/{id}/ssh``: tunnel status / bring it up / tear it
  down together with the owned remote serve.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any, Callable

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from hermes_cli import gateway_connections as store
from hermes_cli import gateway_connections_oauth as oauth
from hermes_cli import gateway_connections_ssh as ssh
from hermes_cli.dashboard_auth.prefix import resolve_public_url

router = APIRouter()
_log = logging.getLogger(__name__)

_STATUS: tuple[tuple[type, int], ...] = (
    (store.NoSuchConnection, 404),
    (store.ConnectionStoreError, 400),
    (store.ConnectionStoreBusy, 503),
    (oauth.NotSignedIn, 401),
    (oauth.OAuthSignInError, 502),
    (ssh.SshReachError, 502),
)


def http_error(exc: Exception) -> HTTPException | None:
    for kind, status in _STATUS:
        if isinstance(exc, kind):
            detail: Any = str(exc)
            if isinstance(exc, ssh.SshReachError):
                detail = {"message": str(exc), "kind": exc.kind}
            return HTTPException(status_code=status, detail=detail)
    return None


async def _call(fn: Callable[[], Any]) -> Any:
    try:
        return await run_in_threadpool(fn)
    except Exception as exc:
        mapped = http_error(exc)
        if mapped is None:
            raise
        raise mapped from exc


def _ssh_entry(connection_id: str) -> dict:
    entry = next((c for c in store.read_registry()["connections"] if c["id"] == connection_id), None)
    if entry is None:
        raise store.NoSuchConnection(f'No connection with id "{connection_id}".')
    if entry.get("kind") != "ssh":
        raise store.ConnectionStoreError(f'"{entry.get("label")}" is not an SSH connection.')
    return entry


# ── OAuth ────────────────────────────────────────────────────────────────────


@router.get("/api/gateway-connections/{connection_id}/oauth")
async def oauth_status(connection_id: str) -> dict:
    return {"ok": True, **await _call(lambda: oauth.sign_in_status(connection_id))}


@router.post("/api/gateway-connections/{connection_id}/oauth/start")
async def oauth_start(connection_id: str, request: Request, body: dict = Body(default={})) -> dict:
    state = request.app.state
    port = getattr(state, "bound_port", None)
    if not port:
        raise HTTPException(status_code=503, detail="This gateway's listener has not bound a port yet.")
    provider = str(body.get("provider") or "") if isinstance(body, dict) else ""
    public_url = resolve_public_url(state)
    started = await _call(lambda: oauth.start_sign_in(
        connection_id, bound_host=str(getattr(state, "bound_host", "") or ""), bound_port=int(port),
        provider=provider, public_url=public_url))
    return {"ok": True, **started}


@router.post("/api/gateway-connections/{connection_id}/oauth/complete")
async def oauth_complete(connection_id: str, body: dict = Body(...)) -> dict:
    url = str(body.get("url") or "") if isinstance(body, dict) else ""
    # The flight is matched to this connection before its code is redeemed (a mismatch is a 400
    # that leaves the other connection's flight usable).
    return {"ok": True, **await _call(lambda: oauth.complete_from_url(url, connection_id=connection_id))}


@router.delete("/api/gateway-connections/{connection_id}/oauth")
async def oauth_sign_out(connection_id: str) -> dict:
    await _call(lambda: oauth.sign_out(connection_id))
    return {"ok": True}


_CALLBACK_STYLE = (
    "body{font:15px/1.5 system-ui,-apple-system,sans-serif;margin:3rem auto;"
    "max-width:36rem;padding:0 1.25rem;text-align:center}"
    ".copy-box{display:flex;flex-wrap:wrap;gap:.5rem;justify-content:center;"
    "align-items:center;margin-top:1.25rem}"
    "#cb-url{flex:1 1 18rem;min-width:14rem;padding:.45rem .6rem;"
    "font:13px ui-monospace,monospace}"
    "#copy-url{padding:.45rem .85rem;font:14px system-ui,sans-serif;cursor:pointer}"
    "#copy-status{flex-basis:100%;font-size:13px;min-height:1.25rem}"
)

_CALLBACK_DONE_SCRIPT = (
    "try { history.replaceState(null, '', location.pathname); } catch {}\n"
    "try {\n"
    "  if (typeof BroadcastChannel !== 'undefined') {\n"
    "    const ch = new BroadcastChannel('hermes.webapp.oauth.done');\n"
    "    ch.postMessage({ type: 'done' });\n"
    "    ch.close();\n"
    "  }\n"
    "} catch {}\n"
    "try { window.close(); } catch {}"
)

_CALLBACK_COPY_SCRIPT = (
    "(() => {\n"
    "  const input = document.getElementById('cb-url');\n"
    "  const btn = document.getElementById('copy-url');\n"
    "  const status = document.getElementById('copy-status');\n"
    "  const href = window.location.href;\n"
    "  if (input) input.value = href;\n"
    "  if (btn) {\n"
    "    btn.addEventListener('click', async () => {\n"
    "      try {\n"
    "        if (navigator.clipboard && navigator.clipboard.writeText) {\n"
    "          await navigator.clipboard.writeText(href);\n"
    "          if (status) status.textContent = 'Copied';\n"
    "          return;\n"
    "        }\n"
    "      } catch {}\n"
    "      if (input) { input.focus(); input.select(); }\n"
    "      if (status) status.textContent = 'Select and copy the URL above';\n"
    "    });\n"
    "  }\n"
    "})();"
)

_CALLBACK_ERROR_COPY: dict[str, str] = {
    "unknown_flight": (
        "This sign-in was not started on this Hermes instance or has expired. "
        "If you started it from another machine's Hermes Webapp, copy this page's "
        "full address and paste it into Settings \u2192 Gateways on that Webapp."
    ),
    "upstream_error": (
        "The remote gateway refused the sign-in. "
        "Return to Settings \u2192 Gateways and try again."
    ),
    "exchange_failed": (
        "Could not finish signing in. "
        "Return to Settings \u2192 Gateways and try again."
    ),
}


def _render_oauth_callback_response(*, ok: bool, kind: str = "ok") -> HTMLResponse:
    """Render a CSP-hardened, non-reflecting OAuth callback HTML response."""
    nonce = secrets.token_urlsafe(16)
    headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        ),
    }
    if ok:
        title = "&#10003; Signed in"
        body = (
            "<h2>&#10003; Signed in</h2>"
            "<p>You can close this tab and return to Hermes.</p>"
            f'<script nonce="{nonce}">{_CALLBACK_DONE_SCRIPT}</script>'
        )
        status_code = 200
    else:
        title = "Sign-in failed"
        message = _CALLBACK_ERROR_COPY.get(kind, _CALLBACK_ERROR_COPY["exchange_failed"])
        controls = ""
        if kind == "unknown_flight":
            controls = (
                '<div class="copy-box">'
                '<input id="cb-url" type="text" readonly aria-label="Sign-in redirect URL">'
                '<button id="copy-url" type="button">Copy redirect URL</button>'
                '<span id="copy-status" role="status" aria-live="polite"></span>'
                "</div>"
                f'<script nonce="{nonce}">{_CALLBACK_COPY_SCRIPT}</script>'
            )
        body = f"<h2>Sign-in failed</h2><p>{message}</p>{controls}"
        status_code = 400

    page = (
        '<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
        f"<title>{title}</title>"
        f'<style nonce="{nonce}">{_CALLBACK_STYLE}</style>'
        f"<body>{body}</body>"
    )
    return HTMLResponse(page, status_code=status_code, headers=headers)


@router.get(oauth.CALLBACK_PATH)
async def oauth_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    """The native redirect the remote sends the browser to. Answers a page only: the tokens stay
    on this server."""
    try:
        await run_in_threadpool(lambda: oauth.complete_sign_in(
            code=code, state=state, error=error, error_description=error_description))
    except (oauth.OAuthSignInError, store.NoSuchConnection, store.ConnectionStoreError,
            store.ConnectionStoreBusy) as exc:
        kind = getattr(exc, "kind", "exchange_failed")
        _log.warning("webapp oauth callback failed (%s): %s", kind, type(exc).__name__)
        return _render_oauth_callback_response(ok=False, kind=kind)
    return _render_oauth_callback_response(ok=True)


# ── SSH ──────────────────────────────────────────────────────────────────────


def _tunnel_view(connection_id: str) -> dict:
    status = ssh.tunnel_status(connection_id)
    return {"ok": True, "connected": status is not None, **(status or {})}


@router.get("/api/gateway-connections/{connection_id}/ssh")
async def ssh_status(connection_id: str) -> dict:
    return await _call(lambda: (_ssh_entry(connection_id), _tunnel_view(connection_id))[1])


@router.post("/api/gateway-connections/{connection_id}/ssh")
async def ssh_connect(connection_id: str) -> dict:
    return await _call(lambda: (ssh.ensure_tunnel(_ssh_entry(connection_id)), _tunnel_view(connection_id))[1])


@router.delete("/api/gateway-connections/{connection_id}/ssh")
async def ssh_disconnect(connection_id: str) -> dict:
    return {"ok": True, "disconnected": await _call(lambda: ssh.disconnect(connection_id))}
