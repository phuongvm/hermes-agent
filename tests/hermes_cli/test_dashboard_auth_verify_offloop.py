"""Regression tests for off-loop access-token verification and zero-TTL singleflight (ISS-06 Cluster A)."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from types import SimpleNamespace
from typing import Optional

import httpx
import pytest
from starlette.requests import Request

from hermes_cli import web_server
from hermes_cli.dashboard_auth import (
    DashboardAuthProvider,
    LoginStart,
    ProviderError,
    RefreshExpiredError,
    Session,
    clear_providers,
    register_provider,
)
from hermes_cli import web_server_chat
from hermes_cli.dashboard_auth import middleware as auth_middleware_mod
from hermes_cli.dashboard_auth.cookies import SESSION_AT_COOKIE, SESSION_PROVIDER_COOKIE


class _BlockingSessionProvider(DashboardAuthProvider):
    name = "blocking-oidc"
    display_name = "Blocking OIDC"

    def __init__(self, *, hold_seconds: float = 0.5) -> None:
        self.hold_seconds = hold_seconds
        self.entered = threading.Event()
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.verify_calls = 0
        self.revoked_tokens: set[str] = set()
        self.outage_message: Optional[str] = None
        self.valid_tokens: dict[str, Session] = {}

    def mint(self, token: str = "valid-access-token", user_id: str = "alice") -> Session:
        session = Session(
            user_id=user_id,
            email=f"{user_id}@example.com",
            display_name=user_id.title(),
            org_id="org-1",
            provider=self.name,
            expires_at=int(time.time()) + 3600,
            access_token=token,
            refresh_token=f"rt-{token}",
        )
        self.valid_tokens[token] = session
        return session

    def start_login(self, *, redirect_uri: str) -> LoginStart:
        return LoginStart(authorize_url=redirect_uri, state="s", code_verifier="v")

    def complete_login(self, *, code: str, state: str, code_verifier: str, redirect_uri: str) -> Session:
        return self.mint()

    def verify_session(self, *, access_token: str) -> Optional[Session]:
        with self.lock:
            self.verify_calls += 1
        self.entered.set()
        if self.hold_seconds > 0:
            self.release.wait(self.hold_seconds)
        if self.outage_message is not None:
            raise ProviderError(self.outage_message)
        if access_token in self.revoked_tokens:
            return None
        return self.valid_tokens.get(access_token)

    def refresh_session(self, *, refresh_token: str) -> Session:
        raise RefreshExpiredError("no refresh")

    def revoke_session(self, *, refresh_token: str) -> None:
        for token, session in list(self.valid_tokens.items()):
            if session.refresh_token == refresh_token:
                self.revoked_tokens.add(token)


@pytest.fixture
def gated_env(monkeypatch):
    clear_providers()
    prev_host = getattr(web_server.app.state, "bound_host", None)
    prev_port = getattr(web_server.app.state, "bound_port", None)
    prev_required = getattr(web_server.app.state, "auth_required", None)
    prev_ready = getattr(web_server.app.state, "startup_ready", None)
    prev_mod_ready = web_server._startup_ready

    web_server.app.state.bound_host = "hermes.example"
    web_server.app.state.bound_port = 443
    web_server.app.state.auth_required = True
    web_server.set_startup_ready(True)
    try:
        yield
    finally:
        clear_providers()
        web_server.app.state.bound_host = prev_host
        web_server.app.state.bound_port = prev_port
        web_server.app.state.auth_required = prev_required
        web_server.set_startup_ready(prev_mod_ready)
        if prev_ready is None and hasattr(web_server.app.state, "startup_ready"):
            delattr(web_server.app.state, "startup_ready")
        elif prev_ready is not None:
            web_server.app.state.startup_ready = prev_ready


def _fake_ws(
    *,
    token: str,
    path: str = "/api/pty",
    client_host: str = "203.0.113.10",
    host_header: str = "hermes.example",
):
    closed: list[tuple[int, str]] = []

    async def _close(code: int = 1000, reason: str = "") -> None:
        closed.append((code, reason))

    headers_map = {"host": host_header, "origin": f"https://{host_header}"}

    class _Headers:
        def get(self, key: str, default: str = "") -> str:
            return headers_map.get(key.lower(), default)

        def getlist(self, key: str) -> list[str]:
            val = headers_map.get(key.lower())
            return [val] if val is not None else []

        def items(self):
            return list(headers_map.items())

        def __contains__(self, key: object) -> bool:
            return isinstance(key, str) and key.lower() in headers_map

    return SimpleNamespace(
        query_params={"token": token},
        headers=_Headers(),
        cookies={},
        client=SimpleNamespace(host=client_host, port=54321),
        url=SimpleNamespace(path=path, scheme="wss"),
        scope={
            "type": "websocket",
            "path": path,
            "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers_map.items()],
            "subprotocols": [],
            "client": (client_host, 54321),
            "scheme": "wss",
            "app": web_server.app,
        },
        close=_close,
        _closed=closed,
    )


async def _measure_ticks_during_call(provider: _BlockingSessionProvider, coro):
    ticks = 0
    stop = asyncio.Event()

    async def _heartbeat() -> None:
        nonlocal ticks
        while not stop.is_set():
            # health: allow HX013 -- heartbeat interval proving event loop keeps ticking during 0.5s sync verify_session
            await asyncio.sleep(0.01)
            if provider.entered.is_set():
                ticks += 1
                if ticks >= 8:
                    provider.release.set()

    hb = asyncio.create_task(_heartbeat())
    await asyncio.sleep(0)
    try:
        result = await coro
    finally:
        provider.release.set()
        stop.set()
        await hb
    return result, ticks


def test_bearer_cookie_and_plugin_query_verify_run_off_event_loop(gated_env):
    async def _scenario() -> None:
        transport = httpx.ASGITransport(app=web_server.app)
        async with httpx.AsyncClient(transport=transport, base_url="https://hermes.example") as client:
            # 1. Bearer path (_serve_bearer)
            bearer_provider = _BlockingSessionProvider(hold_seconds=0.5)
            bearer_provider.mint("tok-bearer", user_id="bearer-user")
            clear_providers()
            register_provider(bearer_provider)

            resp, bearer_ticks = await _measure_ticks_during_call(
                bearer_provider,
                client.get("/api/auth/me", headers={"Authorization": "Bearer tok-bearer"}),
            )
            assert resp.status_code == 200
            assert resp.json()["user_id"] == "bearer-user"
            assert bearer_ticks >= 5, f"Bearer verify stalled event loop (ticks={bearer_ticks})"

            # 2. Session cookie path (gated_auth_middleware cookie `at`)
            cookie_provider = _BlockingSessionProvider(hold_seconds=0.5)
            cookie_provider.mint("tok-cookie", user_id="cookie-user")
            clear_providers()
            register_provider(cookie_provider)

            resp, cookie_ticks = await _measure_ticks_during_call(
                cookie_provider,
                client.get(
                    "/api/auth/me",
                    headers={
                        "Cookie": (
                            f"__Host-{SESSION_AT_COOKIE}=tok-cookie; "
                            f"__Host-{SESSION_PROVIDER_COOKIE}={cookie_provider.name}"
                        )
                    },
                ),
            )
            assert resp.status_code == 200
            assert resp.json()["user_id"] == "cookie-user"
            assert cookie_ticks >= 5, f"Cookie verify stalled event loop (ticks={cookie_ticks})"

            # 3. /api/plugins/* query-token path (gated_auth_middleware query_token)
            plugin_provider = _BlockingSessionProvider(hold_seconds=0.5)
            plugin_provider.mint("tok-plugin", user_id="plugin-user")
            clear_providers()
            register_provider(plugin_provider)

            resp, plugin_ticks = await _measure_ticks_during_call(
                plugin_provider,
                client.get("/api/plugins/nonexistent-test-plugin/ping", params={"token": "tok-plugin"}),
            )
            # Authenticated past gated_auth_middleware (404 from plugin gate, not 401 from auth gate).
            assert resp.status_code == 404
            assert plugin_ticks >= 5, f"Plugin query-token verify stalled event loop (ticks={plugin_ticks})"

    asyncio.run(_scenario())


def test_ws_gate_and_ws_auth_ok_async_verify_off_event_loop_and_preserve_rejections(gated_env):
    assert hasattr(web_server_chat, "_ws_auth_reason_async"), "_ws_auth_reason_async missing"
    assert hasattr(web_server_chat, "_ws_auth_ok_async"), "_ws_auth_ok_async missing"

    async def _scenario() -> None:
        # 1. _ws_gate (/api/pty, /api/console, /api/host-terminal) off-loop acceptance
        pty_provider = _BlockingSessionProvider(hold_seconds=0.5)
        pty_provider.mint("tok-pty", user_id="pty-user")
        clear_providers()
        register_provider(pty_provider)

        ws_pty = _fake_ws(token="tok-pty", path="/api/pty")
        gate_result, pty_ticks = await _measure_ticks_during_call(
            pty_provider,
            web_server_chat._ws_gate(ws_pty, "pty"),
        )
        assert gate_result == ("203.0.113.10", "gated", "token")
        assert getattr(ws_pty, "_hermes_auth_identity", None) == {
            "user_id": "pty-user",
            "provider": pty_provider.name,
        }
        assert pty_ticks >= 5, f"_ws_gate verify stalled event loop (ticks={pty_ticks})"

        # 2. _ws_auth_ok_async (/api/ws, audio streams, plugin sockets) off-loop acceptance
        ws_provider = _BlockingSessionProvider(hold_seconds=0.5)
        ws_provider.mint("tok-ws", user_id="ws-user")
        clear_providers()
        register_provider(ws_provider)

        ws_conn = _fake_ws(token="tok-ws", path="/api/ws")
        ok, ws_ticks = await _measure_ticks_during_call(
            ws_provider,
            web_server_chat._ws_auth_ok_async(ws_conn),
        )
        assert ok is True
        assert ws_ticks >= 5, f"_ws_auth_ok_async verify stalled event loop (ticks={ws_ticks})"

        # 3. Rejection parity: invalid token & ProviderError (token_unavailable)
        fast_provider = _BlockingSessionProvider(hold_seconds=0.0)
        clear_providers()
        register_provider(fast_provider)

        ws_bad = _fake_ws(token="tok-invalid", path="/api/ws")
        assert await web_server_chat._ws_auth_reason_async(ws_bad) == ("token_invalid", "token")
        assert await web_server_chat._ws_auth_ok_async(_fake_ws(token="tok-invalid", path="/api/ws")) is False

        fast_provider.outage_message = "oidc db locked"
        ws_outage = _fake_ws(token="tok-any", path="/api/pty")
        assert await web_server_chat._ws_auth_reason_async(ws_outage) == ("token_unavailable", "token")
        assert await web_server_chat._ws_gate(ws_outage, "pty") is None
        assert ws_outage._closed == [(4401, "auth: token_unavailable")]

    asyncio.run(_scenario())


def test_concurrent_identical_token_burst_coalesces_to_single_provider_call_without_raw_key(gated_env):
    assert hasattr(auth_middleware_mod, "verify_access_token_async"), "verify_access_token_async missing"

    async def _scenario() -> None:
        provider = _BlockingSessionProvider(hold_seconds=2.0)
        secret_token = "secret-burst-access-token-xyz"
        provider.mint(secret_token, user_id="burst-user")
        clear_providers()
        register_provider(provider)

        transport = httpx.ASGITransport(app=web_server.app)
        async with httpx.AsyncClient(transport=transport, base_url="https://hermes.example") as client:
            tasks = [
                asyncio.create_task(
                    client.get("/api/auth/me", headers={"Authorization": f"Bearer {secret_token}"})
                )
                for _ in range(8)
            ]
            deadline = time.monotonic() + 3.0
            while not provider.entered.is_set() and time.monotonic() < deadline:
                # health: allow HX013 -- bounded poll waiting for worker entry before releasing burst
                await asyncio.sleep(0.005)
            assert provider.entered.is_set(), "Provider verify_session was never entered"
            # Give all 8 coroutines an event-loop turn to reach the singleflight table while in flight.
            for _ in range(5):
                await asyncio.sleep(0)

            # Inspect in-flight keys to ensure raw secret token is never used as a dict key.
            flights = getattr(auth_middleware_mod, "_VERIFY_FLIGHTS", None)
            if flights is not None:
                for pending in flights.values():
                    for key in list(pending):
                        assert secret_token not in repr(key)
                        assert secret_token.encode("utf-8") not in repr(key).encode("utf-8")

            provider.release.set()
            responses = await asyncio.gather(*tasks)

        assert [r.status_code for r in responses] == [200] * 8
        assert all(r.json()["user_id"] == "burst-user" for r in responses)
        assert provider.verify_calls == 1, (
            f"Expected 8 concurrent identical-token requests to coalesce into 1 verify_session call, got {provider.verify_calls}"
        )

    asyncio.run(_scenario())


def test_single_waiter_cancellation_does_not_poison_sibling_waiters(gated_env):
    assert hasattr(auth_middleware_mod, "verify_access_token_async"), "verify_access_token_async missing"

    def _make_request() -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/auth/me",
                "headers": [(b"host", b"hermes.example")],
                "query_string": b"",
                "client": ("203.0.113.10", 12345),
                "scheme": "https",
                "app": web_server.app,
            }
        )

    async def _scenario() -> None:
        provider = _BlockingSessionProvider(hold_seconds=2.0)
        provider.mint("tok-cancel-test", user_id="survivor")
        clear_providers()
        register_provider(provider)

        waiter_1 = asyncio.create_task(
            auth_middleware_mod.verify_access_token_async(
                _make_request(), access_token="tok-cancel-test", audit=False
            )
        )
        waiter_2 = asyncio.create_task(
            auth_middleware_mod.verify_access_token_async(
                _make_request(), access_token="tok-cancel-test", audit=False
            )
        )

        deadline = time.monotonic() + 3.0
        while not provider.entered.is_set() and time.monotonic() < deadline:
            # health: allow HX013 -- bounded poll waiting for worker entry before cancelling waiter_1
            await asyncio.sleep(0.005)
        for _ in range(3):
            await asyncio.sleep(0)

        waiter_1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter_1

        provider.release.set()
        session = await waiter_2
        assert session is not None and session.user_id == "survivor"
        assert provider.verify_calls == 1

        # Next call after completion must re-verify (flight slot removed on completion).
        again = await auth_middleware_mod.verify_access_token_async(
            _make_request(), access_token="tok-cancel-test", audit=False
        )
        assert again is not None and again.user_id == "survivor"
        assert provider.verify_calls == 2

    asyncio.run(_scenario())


def test_revocation_and_provider_error_propagate_immediately_with_zero_caching_lag(gated_env):
    async def _scenario() -> None:
        provider = _BlockingSessionProvider(hold_seconds=0.0)
        minted = provider.mint("tok-immediate", user_id="immediate-user")
        clear_providers()
        register_provider(provider)

        transport = httpx.ASGITransport(app=web_server.app)
        cookie_header = {
            "Cookie": (
                f"__Host-{SESSION_AT_COOKIE}=tok-immediate; "
                f"__Host-{SESSION_PROVIDER_COOKIE}={provider.name}"
            )
        }
        async with httpx.AsyncClient(transport=transport, base_url="https://hermes.example") as client:
            ok_resp = await client.get("/api/auth/me", headers=cookie_header)
            assert ok_resp.status_code == 200
            assert provider.verify_calls == 1

            # Backing-store outage right after success -> immediate 503 without clearing cookies.
            provider.outage_message = "SQLite lock timeout"
            outage_resp = await client.get("/api/auth/me", headers=cookie_header)
            assert outage_resp.status_code == 503
            set_cookies = outage_resp.headers.get_list("set-cookie")
            assert not any("Max-Age=0" in header for header in set_cookies), set_cookies
            assert provider.verify_calls == 2

            # Recovery + immediate revocation -> immediate 401 (0ms stale positive cache).
            provider.outage_message = None
            recovered_resp = await client.get(
                "/api/auth/me",
                headers={"Authorization": "Bearer tok-immediate"},
            )
            assert recovered_resp.status_code == 200
            assert provider.verify_calls == 3

            provider.revoke_session(refresh_token=minted.refresh_token)
            revoked_resp = await client.get(
                "/api/auth/me",
                headers={"Authorization": "Bearer tok-immediate"},
            )
            assert revoked_resp.status_code == 401
            assert provider.verify_calls == 4

    asyncio.run(_scenario())


def test_auth_verify_isolated_from_wedged_default_asyncio_executor(gated_env):
    async def _scenario() -> None:
        provider = _BlockingSessionProvider(hold_seconds=0.0)
        provider.mint("tok-isolated", user_id="isolated-user")
        clear_providers()
        register_provider(provider)

        wedged_started = threading.Event()
        wedged_release = threading.Event()
        default_pool = ThreadPoolExecutor(max_workers=1)
        loop = asyncio.get_running_loop()
        loop.set_default_executor(default_pool)

        def _wedge() -> None:
            wedged_started.set()
            wedged_release.wait(10.0)

        wedge_fut = loop.run_in_executor(None, _wedge)
        assert wedged_started.wait(2.0), "Default executor worker never started"
        try:
            transport = httpx.ASGITransport(app=web_server.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://hermes.example") as client:
                resp = await asyncio.wait_for(
                    client.get("/api/auth/me", headers={"Authorization": "Bearer tok-isolated"}),
                    timeout=2.0,
                )
            assert resp.status_code == 200
            assert resp.json()["user_id"] == "isolated-user"
        finally:
            wedged_release.set()
            await wedge_fut
            default_pool.shutdown(wait=True)

    asyncio.run(_scenario())
