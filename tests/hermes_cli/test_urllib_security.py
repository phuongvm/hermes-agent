"""Wire-level tests for credential-safe stdlib urllib redirects."""

from __future__ import annotations

import array
import asyncio
import concurrent.futures
import contextvars
from dataclasses import dataclass
import email.message
import gc
import gzip
import http.client
import importlib
import io
import json
import logging
import pickle
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import queue
import socket
import ssl
from threading import Barrier, Lock, Thread
import types
from typing import Any
import urllib.error
import urllib.request
import urllib.response
import weakref

import pytest

from hermes_cli import urllib_security
from hermes_cli.urllib_security import NoRedirectHandler, SafeCredentialRedirectHandler, dials_loopback, open_credentialed_url, open_tls_or_loopback_url, url_origin


class _Response:
    def __init__(self, payload: bytes = b"{}") -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self) -> bytes:
        return self._payload


_FINALIZER_EVENTS: list[int] = []


def _record_module_finalizer(obj: Any) -> None:
    _FINALIZER_EVENTS.append(getattr(obj, "number", -1))


_ModuleLease = type("_ModuleLease", (), {"__init__": lambda self: setattr(self, "number", 7), "__del__": _record_module_finalizer})
_InheritedModuleLease = type("_InheritedModuleLease", (_ModuleLease,), {})


class _RecordingHandler(BaseHTTPRequestHandler):
    redirect_to = ""
    redirect_status = 302
    requests: list[tuple[str, dict[str, str]]] = []

    def _record(self) -> None:
        type(self).requests.append((
            self.command,
            {name.lower(): value for name, value in self.headers.items()},
        ))

    def do_GET(self):
        if self.path.startswith("/redirect"):
            self.send_response(type(self).redirect_status)
            self.send_header("Location", type(self).redirect_to)
            self.end_headers()
            return
        self._record()
        body = json.dumps({"data": []}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == "/redirect":
            self.send_response(type(self).redirect_status)
            self.send_header("Location", type(self).redirect_to)
            self.end_headers()
            return
        self._record()
        self.send_response(200)
        self.end_headers()

    def log_message(self, _format, *_args):
        pass


def _server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server


def _credential_headers() -> dict[str, str]:
    return {
        "Authorization": "Bearer secret",
        "Cookie": "session=secret",
        "CF-Access-Client-Secret": "cloudflare-secret",
        "X-Custom-Auth": "tenant-secret",
        "Accept": "application/json",
        "User-Agent": "hermes-test",
    }


def test_cross_host_redirect_drops_arbitrary_credentials_on_wire():
    source = _server()
    sink = _server()
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://localhost:{sink.server_port}/sink"
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{source.server_port}/redirect",
            headers=_credential_headers(),
        )
        with open_credentialed_url(request, timeout=3) as response:
            response.read()
    finally:
        source.shutdown()
        sink.shutdown()

    method, headers = _RecordingHandler.requests[-1]
    assert method == "GET"
    assert headers["accept"] == "application/json"
    assert headers["user-agent"] == "hermes-test"
    for name in (
        "authorization",
        "cookie",
        "cf-access-client-secret",
        "x-custom-auth",
    ):
        assert name not in headers


def test_no_redirect_handler_follows_no_redirect_even_on_the_same_origin():
    source = _server()
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://127.0.0.1:{source.server_port}/sink"
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{source.server_port}/redirect",
                                         headers=_credential_headers())
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.build_opener(NoRedirectHandler).open(request, timeout=3)
        refused.value.close()
    finally:
        source.shutdown()

    assert refused.value.code == 302
    assert _RecordingHandler.requests == []


def test_same_host_different_port_drops_credentials_on_wire():
    source = _server()
    sink = _server()
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://127.0.0.1:{sink.server_port}/sink"
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{source.server_port}/redirect",
            headers=_credential_headers(),
        )
        with open_credentialed_url(request, timeout=3) as response:
            response.read()
    finally:
        source.shutdown()
        sink.shutdown()

    _, headers = _RecordingHandler.requests[-1]
    assert "authorization" not in headers
    assert "cf-access-client-secret" not in headers


def test_post_307_remains_rejected_by_urllib():
    request = urllib.request.Request(
        "https://models.example.test/load",
        data=b"{}",
        headers=_credential_headers(),
        method="POST",
    )
    handler = SafeCredentialRedirectHandler(request.full_url)
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(
            request,
            None,
            307,
            "Temporary Redirect",
            {},
            "https://other.example.test/load",
        )


def test_explicit_opener_factory_is_instrumentable_without_security_bypass():
    calls = []

    class _Opener:
        def open(self, request, *, timeout):
            calls.append((request.full_url, timeout))
            return _Response()

    def factory(*handlers):
        assert any(isinstance(h, SafeCredentialRedirectHandler) for h in handlers)
        return _Opener()

    request = urllib.request.Request(
        "https://models.example.test/models", headers={"Authorization": "secret"}
    )
    with open_credentialed_url(request, timeout=7, opener_factory=factory):
        pass
    assert calls == [("https://models.example.test/models", 7)]


def test_installed_request_processor_cannot_resurrect_cross_origin_secret(
    monkeypatch,
):
    source = _server()
    sink = _server()
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://localhost:{sink.server_port}/sink"

    class SecretProcessor(urllib.request.BaseHandler):
        handler_order = float("inf")  # type: ignore[assignment]

        def http_request(self, request):
            request.add_header("X-Installed-Secret", "must-not-cross")
            return request

    installed = urllib.request.build_opener(SecretProcessor())
    installed.addheaders = [("X-Opener-Secret", "also-must-not-cross")]
    monkeypatch.setattr(urllib.request, "_opener", installed)
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{source.server_port}/redirect",
            headers={"Authorization": "Bearer secret"},
        )
        with open_credentialed_url(request, timeout=3) as response:
            response.read()
    finally:
        source.shutdown()
        sink.shutdown()

    _, headers = _RecordingHandler.requests[-1]
    assert "authorization" not in headers
    assert "x-installed-secret" not in headers
    assert "x-opener-secret" not in headers


@pytest.mark.parametrize(("original", "target", "kept"), [
    # Same normalized origin, but the dotted name goes through a proxy where the literal goes direct.
    ("http://127.0.0.1:8080/a", "http://127.0.0.1.:8080/b", False),
    ("http://localhost:8080/a", "http://localhost:8080/other", True),
    ("https://a.example.test/a", "https://a.example.test/other", True),
])
def test_redirect_keeps_credentials_only_when_the_hop_is_dialled_the_same_way(original, target, kept):
    request = urllib.request.Request(original, headers=_credential_headers())
    redirected = SafeCredentialRedirectHandler(original).redirect_request(request, None, 302, "Found", {}, target)
    assert redirected is not None
    assert redirected.has_header("Authorization") is kept


def test_redirect_to_dotted_loopback_reaches_the_proxy_without_installed_or_request_secrets(monkeypatch):
    source = _server()
    proxy = _server()  # records the proxied GET (its absolute URL is not /redirect)
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://127.0.0.1.:{source.server_port}/sink"

    class SecretProcessor(urllib.request.BaseHandler):
        handler_order = float("inf")  # type: ignore[assignment]

        def http_request(self, request):
            request.add_header("X-Installed-Secret", "first-hop-only")
            return request

    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _host: False)  # no OS proxy-exception lists
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": f"http://127.0.0.1:{proxy.server_port}"}), SecretProcessor()))
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{source.server_port}/redirect",
                                         headers=_credential_headers())
        with open_credentialed_url(request, timeout=3) as response:
            response.read()
    finally:
        source.shutdown()
        proxy.shutdown()

    [(_method, headers)] = _RecordingHandler.requests
    assert headers["user-agent"] == "hermes-test"
    assert "authorization" not in headers
    assert "x-installed-secret" not in headers


def test_multihop_redirects_never_resurrect_credentials():
    request = urllib.request.Request("https://a.example.test/models", headers=_credential_headers())
    handler = SafeCredentialRedirectHandler(request.full_url)

    same_origin = handler.redirect_request(request, None, 302, "Found", {}, "https://a.example.test/step-two")
    assert same_origin is not None
    same_headers = {name.lower(): value for name, value in same_origin.header_items()}
    assert "authorization" in same_headers

    cross_origin = handler.redirect_request(same_origin, None, 302, "Found", {}, "https://b.example.test/step-three")
    assert cross_origin is not None
    cross_headers = {name.lower(): value for name, value in cross_origin.header_items()}
    assert "authorization" not in cross_headers and "cf-access-client-secret" not in cross_headers

    returned = handler.redirect_request(cross_origin, None, 302, "Found", {}, "https://a.example.test/final")
    assert returned is not None
    returned_headers = {name.lower(): value for name, value in returned.header_items()}
    assert "authorization" not in returned_headers
    assert "cf-access-client-secret" not in returned_headers


def test_probe_api_models_drops_custom_credentials_on_wire():
    from hermes_cli.models import probe_api_models

    source = _server()
    sink = _server()
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://localhost:{sink.server_port}/sink"
    try:
        result = probe_api_models(
            "provider-key",
            f"http://127.0.0.1:{source.server_port}/redirect/..",
            timeout=3,
            request_headers={
                "CF-Access-Client-Secret": "cloudflare-secret",
                "X-Custom-Auth": "tenant-secret",
            },
        )
    finally:
        source.shutdown()
        sink.shutdown()

    assert result["models"] == []
    _, headers = _RecordingHandler.requests[-1]
    assert "authorization" not in headers
    assert "cf-access-client-secret" not in headers
    assert "x-custom-auth" not in headers


class _LmStudioSourceHandler(BaseHTTPRequestHandler):
    redirect_to = ""

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.send_response(302)
        self.send_header("Location", type(self).redirect_to)
        self.end_headers()

    def log_message(self, format, *_args):
        pass


def test_anthropic_profile_drops_x_api_key_on_redirect(monkeypatch):
    import importlib

    AnthropicProfile = importlib.import_module(
        "plugins.model-providers.anthropic"
    ).AnthropicProfile

    source = _server()
    sink = _server()
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://localhost:{sink.server_port}/sink"

    original_request = urllib.request.Request

    def local_anthropic_request(url, *args, **kwargs):
        if url.startswith("https://api.anthropic.com/v1/models"):
            url = f"http://127.0.0.1:{source.server_port}/redirect"
        return original_request(url, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "Request", local_anthropic_request)
    try:
        result = AnthropicProfile(name="anthropic").fetch_models(
            api_key="anthropic-secret", timeout=3
        )
    finally:
        source.shutdown()
        sink.shutdown()

    assert result == []
    _, headers = _RecordingHandler.requests[-1]
    assert "x-api-key" not in headers
    assert headers["accept"] == "application/json"


def test_azure_catalog_probe_drops_api_key_and_bearer_on_redirect():
    from hermes_cli import azure_detect

    source = _server()
    sink = _server()
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://localhost:{sink.server_port}/sink"
    try:
        status, body = azure_detect._http_get_json(
            f"http://127.0.0.1:{source.server_port}/redirect", "azure-secret", timeout=3
        )
    finally:
        source.shutdown()
        sink.shutdown()

    assert status == 200
    assert body == {"data": []}
    _, headers = _RecordingHandler.requests[-1]
    assert "authorization" not in headers
    assert "api-key" not in headers


def test_azure_anthropic_probe_drops_api_key_and_bearer_on_redirect():
    from hermes_cli import azure_detect

    sink = _server()
    source = ThreadingHTTPServer(("127.0.0.1", 0), _LmStudioSourceHandler)
    Thread(target=source.serve_forever, daemon=True).start()
    _RecordingHandler.requests = []
    _LmStudioSourceHandler.redirect_to = f"http://localhost:{sink.server_port}/sink"
    try:
        azure_detect._probe_anthropic_messages(
            f"http://127.0.0.1:{source.server_port}", "azure-secret"
        )
    finally:
        source.shutdown()
        sink.shutdown()

    _, headers = _RecordingHandler.requests[-1]
    assert "authorization" not in headers
    assert "api-key" not in headers


def _clear_ca_bundle_env(monkeypatch) -> None:
    for name in ("HERMES_CA_BUNDLE", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)


def test_hermes_owned_opener_uses_resolved_https_context(monkeypatch):
    from hermes_cli import urllib_security

    context = ssl.create_default_context()
    monkeypatch.setattr(urllib.request, "_opener", None)
    monkeypatch.setattr(urllib_security, "_resolved_https_context", lambda: context)
    opener = urllib_security._secure_opener_from_installed_policy("https://models.example.test/catalog")
    https_handlers = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(https_handlers) == 1 and getattr(https_handlers[0], "_context", None) is context


def test_resolved_https_context_defers_to_the_platform_store(monkeypatch, tmp_path):
    """Hermes-owned urllib openers verify against the OS certificate store.

    None means "urllib's default context", which — with truststore installed
    process-wide — IS the platform verifier. There is no CA-bundle ladder
    here any more: a stale or bogus env var must not steer or break trust,
    which is precisely what the removed env/certifi ladder used to do.
    """
    from hermes_cli import urllib_security

    assert urllib_security._resolved_https_context() is None

    for var in ("HERMES_CA_BUNDLE", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.setenv(var, str(tmp_path / "nope.pem"))
    assert urllib_security._resolved_https_context() is None


def test_resolved_https_context_installs_the_platform_verifier():
    """Resolving trust for a Hermes opener must put truststore in force."""
    from hermes_cli import urllib_security

    urllib_security._resolved_https_context()
    assert ssl.SSLContext.__module__.startswith("truststore")


def test_installed_https_context_is_preserved(monkeypatch):
    from hermes_cli import urllib_security

    context = ssl.create_default_context()
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.HTTPSHandler(context=context)))
    monkeypatch.setattr(urllib_security, "_resolved_https_context", lambda: (_ for _ in ()).throw(AssertionError("installed TLS policy must remain authoritative")))
    opener = urllib_security._secure_opener_from_installed_policy("https://models.example.test/catalog")
    https_handlers = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(https_handlers) == 1 and getattr(https_handlers[0], "_context", None) is context


def test_tls_or_loopback_opener_refuses_a_plaintext_remote_url_before_opening_it(monkeypatch):
    opened = []

    class _Recorder(urllib.request.BaseHandler):
        handler_order = 490

        def http_open(self, req):
            opened.append(req.full_url)
            raise urllib.error.URLError("recorded, not sent")

    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(_Recorder()))
    request = urllib.request.Request("http://relay.example/relay/provision", headers={"Authorization": "Bearer x"})

    with pytest.raises(urllib.error.URLError, match="https://"):
        open_tls_or_loopback_url(request, timeout=3)
    assert opened == []


def test_a_remote_tls_request_keeps_its_credentials(monkeypatch):
    # The loopback-hop rule only narrows a plaintext loopback start; a TLS start keeps its headers.
    seen = []

    class _Transport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            seen.append(req.get_header("Authorization"))
            raise urllib.error.URLError("recorded, not sent")

    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _Transport()))
    request = urllib.request.Request("https://relay.example.test/relay/media/abc", headers={"Authorization": "Bearer x"})
    with pytest.raises(urllib.error.URLError, match="recorded"):
        open_credentialed_url(request, timeout=3)
    assert seen == ["Bearer x"]


def test_loopback_redirect_keeps_remote_https_proxy(monkeypatch):
    class StopBeforeTLS(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            raise urllib.error.URLError(f"dial target: {req.host}")

    source = _server()
    monkeypatch.setattr(_RecordingHandler, "redirect_to", "https://relay.example.test/enroll")
    monkeypatch.setattr(_RecordingHandler, "redirect_status", 302)
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    proxy = urllib.request.ProxyHandler({"https": "http://proxy.example.test:8080"})
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(proxy, StopBeforeTLS()))
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{source.server_port}/redirect")
        with pytest.raises(urllib.error.URLError, match="dial target: proxy.example.test:8080"):
            open_tls_or_loopback_url(request, timeout=3)
    finally:
        source.shutdown()
        source.server_close()


@pytest.mark.parametrize(("url", "direct"), [
    ("http://localhost:9/relay", True), ("http://LOCALHOST:9/relay", True), ("http://localhost.:9/relay", True),
    ("http://127.0.0.1:9/relay", True), ("http://[::1]:9/relay", True),
    ("http://localhost..:9/relay", False), ("http://127.0.0.1.:9/relay", False), ("http://relay.example.test/relay", False),
])
def test_dials_loopback_accepts_only_localhost_with_at_most_one_trailing_dot_or_an_exact_literal(url, direct):
    # The resolver sees the name unchanged; only these spellings are dialled on this machine directly.
    assert dials_loopback(url) is direct


def _live_bootstrap():
    # test_hermes_bootstrap._fresh_import() replaces sys.modules["hermes_bootstrap"] in multi-file runs.
    return importlib.import_module("hermes_bootstrap")


def _make_tagged_dns_timeout(host: str, message_host: str | None = None) -> TimeoutError:
    err = TimeoutError(f"DNS resolution timed out for {message_host or host}")
    err._hermes_dns_timeout = True  # type: ignore[attr-defined]
    err._hermes_dns_host = host  # type: ignore[attr-defined]
    return err


_RAW_202_ACCEPTED = b'HTTP/1.1 202 Accepted\r\nContent-Length: 17\r\nConnection: close\r\n\r\n{"accepted":true}'


def _make_accepted_post_handler(post_count: dict[str, int], wire_bodies: list[bytes]):
    class _InMemoryAcceptedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = _FakeRawHttpSocket(_RAW_202_ACCEPTED, wire_bodies)  # type: ignore[assignment]

    class _AcceptedPostHandler(urllib.request.BaseHandler):
        handler_order = 490

        def http_open(self, req):
            post_count["n"] += 1
            conn = _InMemoryAcceptedHTTPConnection("localhost", 80, timeout=req.timeout)
            try:
                conn.request("POST", "/push-inner", body=req.data or b"")
                body = conn.getresponse().read()
            finally:
                conn.close()
            resp = urllib.response.addinfourl(io.BytesIO(body), email.message.Message(), req.full_url, code=202)
            resp.msg = "Accepted"
            return resp

    return _AcceptedPostHandler()


class _FakeRawHttpSocket:
    """In-memory raw HTTP/1.1 socket seam for real stdlib HTTPHandler/HTTPSHandler wire tests."""

    def __init__(self, raw_response: bytes, wire_log: list[bytes] | None = None, lock: Lock | None = None) -> None:
        self._reply = io.BytesIO(raw_response)
        self._wire_log = wire_log
        self._lock = lock

    def sendall(self, data: bytes) -> None:
        if self._wire_log is None:
            return
        if self._lock is not None:
            with self._lock:
                self._wire_log.append(bytes(data))
        else:
            self._wire_log.append(bytes(data))

    def makefile(self, mode: str = "rb", *_args, **_kwargs):
        return self._reply

    def close(self) -> None:
        pass


def test_off_loop_post_bytes_retries_once_on_preconnect_dns_timeout_clears_host_cache_and_redacts_log(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Task 3.1(a): Off-loop non-redirected POST with bytes retries once after 0.25s backoff, clears only target host negative DNS timeout cache, passes remaining budget, and redacts [URLLIB_DNS_RETRY]."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    dns_now = [500.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: dns_now[0], raising=False)
    with hb._DNS_CACHE_LOCK:
        hb._dns_cache_put_locked((("Relay.Example.", 443), 0, socket.SOCK_STREAM), dns_now[0] + 3.0, False, (TimeoutError, ("DNS resolution timed out for Relay.Example.",)))
        hb._dns_cache_put_locked((("other.example", 443), 0, socket.SOCK_STREAM), dns_now[0] + 3.0, False, (TimeoutError, ("DNS resolution timed out for other.example",)))

    clock, slept = [100.0], []
    monkeypatch.setattr(urllib_security, "_urllib_clock", lambda: clock[0], raising=False)
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: (slept.append(s), clock.__setitem__(0, clock[0] + s)), raising=False)
    connect_timeouts: list[Any] = []
    wire_sent: list[bytes] = []

    def _flaky_https_connect(self) -> None:
        connect_timeouts.append(self.timeout)
        if len(connect_timeouts) == 1:
            clock[0] += 3.0
            raise _make_tagged_dns_timeout("relay.example", "Relay.Example.")
        self.sock = _FakeRawHttpSocket(b'HTTP/1.1 200 OK\r\nContent-Length: 18\r\nConnection: close\r\n\r\n{"delivered":true}', wire_sent)

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _flaky_https_connect)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler()))
    request = urllib.request.Request("https://Relay.Example.:443/v1/push?token=super-secret-query&device=xyz", data=b'{"title":"ping"}', headers={"Authorization": "Bearer super-secret-bearer", "Content-Type": "application/json"}, method="POST")
    caplog.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_cli.urllib_security"):
            with open_credentialed_url(request, timeout=15.0) as resp:
                assert resp.read() == b'{"delivered":true}'

        assert slept == [0.25] and len(connect_timeouts) == 2 and connect_timeouts[0] == 15.0 and connect_timeouts[1] == pytest.approx(11.75)
        raw_wire = b"".join(wire_sent)
        assert raw_wire.startswith(b"POST /v1/push?token=super-secret-query&device=xyz HTTP/1.1\r\n") and raw_wire.count(b'{"title":"ping"}') == 1
        with hb._DNS_CACHE_LOCK:
            assert (("Relay.Example.", 443), 0, socket.SOCK_STREAM) not in hb._DNS_CACHE and (("other.example", 443), 0, socket.SOCK_STREAM) in hb._DNS_CACHE
        retry_logs = [r.getMessage() for r in caplog.records if "[URLLIB_DNS_RETRY]" in r.getMessage()]
        assert len(retry_logs) == 1 and "host=relay.example" in retry_logs[0] and "remaining_s=11.75" in retry_logs[0]
        assert all(secret_fragment not in retry_logs[0] for secret_fragment in ("super-secret-query", "super-secret-bearer", "/v1/push", "token="))
        slept.clear()
        sentinel_calls: list[Any] = []
        monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: (sentinel_calls.append(self.timeout), (_ for _ in ()).throw(TimeoutError("DNS resolution timed out for relay.example"))))
        with pytest.raises(urllib.error.URLError):
            open_tls_or_loopback_url(urllib.request.Request("https://relay.example/v1/register", method="GET"), timeout=socket._GLOBAL_DEFAULT_TIMEOUT)  # type: ignore[arg-type]
        assert len(sentinel_calls) == 2 and slept == [0.25]
    finally:
        hb.invalidate_dns_cache()


def test_running_event_loop_performs_zero_dns_timeout_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 3.1(b): Zero retry and zero backoff sleep when called on a running asyncio event loop."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    calls = {"n": 0}

    def _timeout_connect(self) -> None:
        calls["n"] += 1
        raise _make_tagged_dns_timeout("relay.example")

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _timeout_connect)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler()))

    async def _invoke_on_loop() -> None:
        with pytest.raises(urllib.error.URLError):
            open_credentialed_url(urllib.request.Request("https://relay.example/v1/push", data=b"{}", method="POST"), timeout=15.0)

    asyncio.run(_invoke_on_loop())
    assert calls["n"] == 1 and slept == []


@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
@pytest.mark.parametrize(("redirect_code", "redirect_target", "timeout_host"), [(302, "https://hop2.example.test/sink", "hop2.example.test"), (302, "https://relay.example.test/step2", "relay.example.test"), (307, "https://relay.example.test/step2", "relay.example.test")])
def test_redirect_hop_dns_timeout_performs_zero_retries(monkeypatch: pytest.MonkeyPatch, opener_fn, redirect_code: int, redirect_target: str, timeout_host: str) -> None:
    """Task 3.1(c) + A1-V2-NB-1: Zero retry when Attempt 1 saw a 302/307 redirect (cross-host or same-host) before hitting a DNS TimeoutError."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    calls: list[str] = []

    def _redirect_then_timeout_connect(self) -> None:
        calls.append(self.host)
        if len(calls) == 1:
            self.sock = _FakeRawHttpSocket(f"HTTP/1.1 {redirect_code} Redirect\r\nLocation: {redirect_target}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii"))
            return
        raise _make_tagged_dns_timeout(timeout_host)

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _redirect_then_timeout_connect)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler()))
    req = urllib.request.Request("https://relay.example.test/step1", method="GET")
    with pytest.raises(urllib.error.URLError):
        opener_fn(req, timeout=15.0)
    assert slept == [] and len(calls) == 2
    tls_handler = urllib_security._TlsOrLoopbackRedirectHandler("https://relay.example.test/step1")
    assert tls_handler._redirect_seen is False
    with pytest.raises(urllib.error.URLError, match="redirect refused"):
        tls_handler.redirect_request(req, io.BytesIO(b""), 302, "Found", {}, "http://evil.example.test/cleartext")
    assert tls_handler._redirect_seen is True


@pytest.mark.parametrize("failure_kind", ["http_503", "gaierror", "tcp_timeout", "redirect_refusal", "mismatched_dns_host"])
def test_non_dns_timeout_errors_perform_zero_retries(monkeypatch: pytest.MonkeyPatch, failure_kind: str) -> None:
    """Task 3.1(c/d): Zero retry on HTTPError, socket.gaierror, TCP TimeoutError, redirect refusal, and mismatched _hermes_dns_host."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    calls = {"n": 0}

    def _non_dns_connect(self) -> None:
        calls["n"] += 1
        if failure_kind == "http_503":
            self.sock = _FakeRawHttpSocket(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        if failure_kind == "gaierror":
            raise socket.gaierror(socket.EAI_NONAME, "nxdomain")
        if failure_kind == "tcp_timeout":
            raise TimeoutError("timed out")
        if failure_kind == "mismatched_dns_host":
            raise _make_tagged_dns_timeout("proxy.other.test", "relay.example.test")
        self.sock = _FakeRawHttpSocket(b"HTTP/1.1 302 Found\r\nLocation: http://evil.example.test/cleartext\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _non_dns_connect)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler()))
    expected_exc = urllib.error.HTTPError if failure_kind == "http_503" else urllib.error.URLError
    opener = open_credentialed_url if failure_kind == "mismatched_dns_host" else open_tls_or_loopback_url
    with pytest.raises(expected_exc):
        opener(urllib.request.Request("https://relay.example.test/v1/push", data=b"{}", method="POST"), timeout=15.0)
    assert calls["n"] == 1 and slept == []


def test_tight_timeout_budget_and_streaming_body_perform_zero_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 3.1(e): Zero retry when remaining numeric timeout budget < 1.25s or request.data is a non-bytes streaming object."""
    clock = [200.0]
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_clock", lambda: clock[0], raising=False)
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    calls = {"n": 0, "elapsed": 0.0}

    def _timed_dns_timeout_connect(self) -> None:
        calls["n"] += 1
        clock[0] += calls["elapsed"]
        raise _make_tagged_dns_timeout("relay.example.test")

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _timed_dns_timeout_connect)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler()))

    for elapsed, budget, body in ((2.80, 4.0, b"{}"), (0.0, 1.0, b"{}"), (1.0, 15.0, io.BytesIO(b"stream-payload"))):
        calls["n"], calls["elapsed"] = 0, elapsed
        req = urllib.request.Request("https://relay.example.test/v1/push", data=body, headers={"Content-Length": str(len(b"stream-payload") if isinstance(body, io.BytesIO) else 2)}, method="POST")
        with pytest.raises(urllib.error.URLError):
            open_credentialed_url(req, timeout=budget)
        assert calls["n"] == 1 and slept == []


def test_cross_origin_credential_stripping_preserved_across_dns_timeout_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 3.1(f): When Attempt 1 hits pre-connect DNS TimeoutError and Attempt 2 receives a cross-origin 302 redirect, all secrets remain stripped on the redirected hop."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    source, sink = _server(), _server()
    _RecordingHandler.requests, _RecordingHandler.redirect_status, _RecordingHandler.redirect_to = [], 302, f"http://localhost:{sink.server_port}/sink"
    orig_http_connect = http.client.HTTPConnection.connect
    attempts = {"n": 0}

    def _first_attempt_dns_timeout_connect(self) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _make_tagged_dns_timeout("127.0.0.1")
        orig_http_connect(self)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", _first_attempt_dns_timeout_connect)
    installed = urllib.request.build_opener(urllib.request.HTTPHandler())
    installed.addheaders = [("X-Opener-Secret", "must-not-cross-on-retry")]
    monkeypatch.setattr(urllib.request, "_opener", installed)
    try:
        with open_credentialed_url(urllib.request.Request(f"http://127.0.0.1:{source.server_port}/redirect", headers=_credential_headers()), timeout=10.0) as response:
            response.read()
    finally:
        source.shutdown()
        sink.shutdown()
    assert slept == [0.25] and attempts["n"] == 3
    method, headers = _RecordingHandler.requests[-1]
    assert method == "GET" and headers["accept"] == "application/json"
    assert headers["user-agent"] == "hermes-test"
    for secret_header in ("authorization", "cookie", "cf-access-client-secret", "x-custom-auth", "x-opener-secret"):
        assert secret_header not in headers


@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
@pytest.mark.parametrize("followup_via_parent", [True, False])
def test_accepted_post_never_replays_when_response_processor_follow_up_hits_dns_timeout(monkeypatch: pytest.MonkeyPatch, opener_fn, followup_via_parent: bool) -> None:
    """Codex v4 A2-B1: Once transport returns an HTTP response (e.g. 202 Accepted on POST /push), a same-host DNS timeout inside a response processor MUST NOT replay the accepted POST."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    wire_sent: list[bytes] = []
    connect_calls = {"n": 0}

    def _push_202_then_status_timeout_connect(self) -> None:
        connect_calls["n"] += 1
        if connect_calls["n"] == 1:
            self.sock = _FakeRawHttpSocket(_RAW_202_ACCEPTED, wire_sent)
            return
        raise _make_tagged_dns_timeout("relay.example.test")

    class _FollowUpStatusProcessor(urllib.request.BaseHandler):
        handler_order = 100

        def https_response(self, req, response):
            if req.full_url.endswith("/push") and response.code == 202:
                if followup_via_parent:
                    return self.parent.open(urllib.request.Request("https://relay.example.test/status", method="GET"), timeout=req.timeout)
                raise urllib.error.URLError(_make_tagged_dns_timeout("relay.example.test"))
            return response

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _push_202_then_status_timeout_connect)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(), _FollowUpStatusProcessor()))
    with pytest.raises(urllib.error.URLError):
        opener_fn(urllib.request.Request("https://relay.example.test/push", data=b'{"notification":"once-only"}', headers={"Authorization": "Bearer secret"}, method="POST"), timeout=15.0)
    assert slept == [] and b"".join(wire_sent).count(b"POST /push HTTP/1.1") == 1


@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
def test_accepted_post_never_replays_when_transport_uses_separate_urlopen(monkeypatch: pytest.MonkeyPatch, opener_fn) -> None:
    """Codex v6 A2-B1: Installed transport that handles POST 202 Accepted and calls separate urllib.request.urlopen() before returning MUST NOT replay the accepted POST."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    seen_requests: list[tuple[str, str]] = []

    class _NestedUrlopenTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            seen_requests.append((req.get_method(), req.full_url))
            if req.full_url.endswith("/push"):
                urllib.request.urlopen(urllib.request.Request("https://relay.example.test/status", method="GET"), timeout=req.timeout)
                resp = urllib.response.addinfourl(io.BytesIO(b'{"accepted":true}'), email.message.Message(), req.full_url, code=202)
                resp.msg = "Accepted"
                return resp
            raise urllib.error.URLError(_make_tagged_dns_timeout("relay.example.test"))

    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _NestedUrlopenTransport()))
    post_req = urllib.request.Request("https://relay.example.test/push", data=b'{"notification":"once-only"}', headers={"Authorization": "Bearer secret"}, method="POST")
    with pytest.raises(urllib.error.URLError):
        opener_fn(post_req, timeout=15.0)
    assert slept == [] and [m for m, u in seen_requests if u.endswith("/push")] == ["POST"]


def test_http_connection_send_provenance_blocks_post_send_replay_while_allowing_real_wire_preconnect_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex v6 A2-B1 + A1-H4 + A1-H6: Transmitting bytes over HTTPConnection.send blocks replay, registered foreign handler attributes never crash retry, and real stdlib HTTPHandler pre-connect DNS timeout retries cleanly."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    server = _server()
    _RecordingHandler.requests = []
    try:
        monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, family=0, type=0, proto=0, flags=0: ((_ for _ in ()).throw(_make_tagged_dns_timeout("localhost")) if host == "localhost" else [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]))

        class _DirectHttpConnectionTransport(urllib.request.BaseHandler):
            handler_order = 490

            def http_open(self, req):
                conn = http.client.HTTPConnection("localhost", server.server_port, timeout=5.0)
                conn.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                conn.sock.connect(("127.0.0.1", server.server_port))
                try:
                    conn.request("POST", "/sink", body=req.data or b"{}", headers={"Content-Length": "2"})
                    conn.getresponse().read()
                finally:
                    conn.close()
                status_conn = http.client.HTTPConnection("localhost", server.server_port, timeout=5.0)
                try:
                    status_conn.request("GET", "/status")
                except OSError as err:
                    raise urllib.error.URLError(err) from err
                finally:
                    status_conn.close()

        monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(_DirectHttpConnectionTransport()))
        for opener_fn in (open_credentialed_url, open_tls_or_loopback_url):
            _RecordingHandler.requests, slept[:] = [], []
            with pytest.raises((urllib.error.URLError, TimeoutError)):
                opener_fn(urllib.request.Request(f"http://localhost:{server.server_port}/sink", data=b"{}", method="POST"), timeout=10.0)
            assert slept == [] and len(_RecordingHandler.requests) == 1

        foreign_callbacks: list[str] = []

        class _ForeignAttrHandler(urllib.request.BaseHandler):
            _requests_started, _redirect_seen, _response_received = ["foreign-list"], "foreign-truthy", "foreign-truthy"

            def http_request(self, req):
                foreign_callbacks.append(req.full_url)
                return req

            https_request = http_request

            def reset_for_retry(self, required_arg):
                raise AssertionError(f"must not call foreign reset_for_retry({required_arg})")

        hb.invalidate_dns_cache()
        _RecordingHandler.requests, dns_calls = [], {"n": 0}

        def _first_dns_timeout_then_loopback(host, port, family=0, type=0, proto=0, flags=0):
            dns_calls["n"] += 1
            if dns_calls["n"] == 1:
                raise _make_tagged_dns_timeout("localhost")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]

        monkeypatch.setattr(socket, "getaddrinfo", _first_dns_timeout_then_loopback)
        monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.HTTPHandler(), _ForeignAttrHandler()))
        req_foreign = urllib.request.Request(f"http://localhost:{server.server_port}/sink", data=b"{}", headers={"Authorization": "Bearer secret"}, method="POST")
        with pytest.raises(urllib.error.URLError):
            open_tls_or_loopback_url(req_foreign, timeout=10.0)
        assert slept == [] and dns_calls["n"] == 1 and len(foreign_callbacks) == 1 and _RecordingHandler.requests == []

        hb.invalidate_dns_cache()
        _RecordingHandler.requests, dns_calls["n"], slept[:] = [], 0, []
        monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.HTTPHandler()))
        req_real = urllib.request.Request(f"http://localhost:{server.server_port}/sink", data=b"{}", headers={"Authorization": "Bearer secret"}, method="POST")
        with open_tls_or_loopback_url(req_real, timeout=10.0) as resp:
            assert resp.status == 200
        assert slept == [0.25] and dns_calls["n"] == 2 and len(_RecordingHandler.requests) == 1
    finally:
        server.shutdown()
        hb.invalidate_dns_cache()


@pytest.mark.parametrize("placement", ["both_in_worker", "split_parent_super_status"])
@pytest.mark.parametrize("dispatch_mode", ["inline", "threadpool", "raw_thread"])
@pytest.mark.parametrize("parent_opener", [open_credentialed_url, open_tls_or_loopback_url])
@pytest.mark.parametrize("child_opener", [open_credentialed_url, open_tls_or_loopback_url])
def test_nested_hermes_openers_never_replay_accepted_parent_post_while_preserving_child_retry(monkeypatch: pytest.MonkeyPatch, placement: str, dispatch_mode: str, parent_opener, child_opener) -> None:
    """Codex v8/v10/v12 A2-B1 + A1-H9: Accepted POST delegated inline, via ThreadPoolExecutor, or via raw Thread MUST NEVER replay (1 POST, 1 wire body, 0 parent retries)."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept, wire_bodies = [], []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    post_count, status_attempts, status_recovers_on_child_retry = {"n": 0}, {"n": 0}, {"enabled": False}

    def _dispatch(fn, *args):
        if dispatch_mode == "inline":
            return fn(*args)
        if dispatch_mode == "threadpool":
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                return executor.submit(fn, *args).result(timeout=12.0)
        outcome: queue.Queue[tuple[bool, Any]] = queue.Queue()

        def _worker() -> None:
            try:
                outcome.put((True, fn(*args)))
            except BaseException as exc:
                outcome.put((False, exc))

        t = Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout=12.0)
        ok, payload = outcome.get(timeout=1.0)
        if ok:
            return payload
        raise payload

    def _run_case() -> None:
        wire_bodies[:], slept[:], post_count["n"], status_attempts["n"] = [], [], 0, 0
        if placement == "both_in_worker":
            def _stock_child_https_connect(self) -> None:
                if int(self.port) == 8443:
                    post_count["n"] += 1
                    self.sock = _FakeRawHttpSocket(_RAW_202_ACCEPTED, wire_bodies)
                    return
                status_attempts["n"] += 1
                if status_recovers_on_child_retry["enabled"] and status_attempts["n"] >= 2:
                    self.sock = _FakeRawHttpSocket(b'HTTP/1.1 200 OK\r\nContent-Length: 15\r\nConnection: close\r\n\r\n{"status":"ok"}')
                    return
                raise _make_tagged_dns_timeout("relay.example.test")

            monkeypatch.setattr(http.client.HTTPSConnection, "connect", _stock_child_https_connect)

            class _OuterForwardingTransport(urllib.request.BaseHandler):
                handler_order = 490

                def _forward(self, req):
                    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler()))
                    with child_opener(urllib.request.Request("https://relay.example.test:8443/push-inner", data=req.data, headers={"Authorization": "Bearer secret"}, method="POST"), timeout=req.timeout) as post_resp:
                        post_resp.read()
                    return child_opener(urllib.request.Request("https://relay.example.test/status", method="GET"), timeout=req.timeout)

                def https_open(self, req):
                    return _dispatch(self._forward, req)

            monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _OuterForwardingTransport()))
            parent_req = urllib.request.Request("https://relay.example.test/push", data=b'{"notification":"nested-once"}', headers={"Authorization": "Bearer secret"}, method="POST")
            if not status_recovers_on_child_retry["enabled"]:
                with pytest.raises(urllib.error.URLError):
                    parent_opener(parent_req, timeout=15.0)
            else:
                with parent_opener(parent_req, timeout=15.0) as ok_resp:
                    assert ok_resp.read() == b'{"status":"ok"}'
            assert post_count["n"] == 1 and b"".join(wire_bodies).count(b'{"notification":"nested-once"}') == 1 and status_attempts["n"] == 2 and slept == [0.25]
            return

        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: (status_attempts.__setitem__("n", status_attempts["n"] + 1), (_ for _ in ()).throw(_make_tagged_dns_timeout("localhost"))))

        class _SplitHTTPHandler(urllib.request.HTTPHandler):
            def _post_only(self, payload: bytes | None, req_timeout: Any) -> None:
                monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _make_accepted_post_handler(post_count, wire_bodies)))
                with child_opener(urllib.request.Request("http://localhost/push-inner", data=payload, headers={"Authorization": "Bearer secret"}, method="POST"), timeout=req_timeout) as post_resp:
                    post_resp.read()

            def http_open(self, req):
                if req.full_url.endswith("/push"):
                    _dispatch(self._post_only, req.data, req.timeout)
                    status = urllib.request.Request("http://localhost/status", method="GET")
                    status.timeout = req.timeout  # type: ignore[attr-defined]
                    return super().http_open(self.http_request(status))  # type: ignore[attr-defined]
                return super().http_open(req)

        monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(_SplitHTTPHandler()))
        with pytest.raises(urllib.error.URLError):
            parent_opener(urllib.request.Request("http://localhost/push", data=b'{"notification":"split-once"}', headers={"Authorization": "Bearer secret"}, method="POST"), timeout=15.0)
        assert post_count["n"] == 1 and b"".join(wire_bodies).count(b'{"notification":"split-once"}') == 1 and status_attempts["n"] == 1 and slept == []

    try:
        status_recovers_on_child_retry["enabled"] = False
        _run_case()
        if placement == "both_in_worker":
            status_recovers_on_child_retry["enabled"] = True
            _run_case()
    finally:
        hb.invalidate_dns_cache()


def test_frozen_dataclass_exception_reason_preserves_urlerror_without_frozen_instance_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex v12 A1-B1: URLError wrapping a @dataclass(frozen=True) Exception reason MUST NOT raise FrozenInstanceError on Hermes openers or native urlopen()."""
    @dataclass(frozen=True)
    class _FrozenReason(Exception):
        code: int = 42

    class _FrozenReasonHandler(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, _req):
            raise urllib.error.URLError(_FrozenReason(code=99))

    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _FrozenReasonHandler()))
    for fn in (lambda r: open_credentialed_url(r, timeout=5.0), lambda r: open_tls_or_loopback_url(r, timeout=5.0), lambda r: urllib.request.urlopen(r, timeout=5.0)):
        with pytest.raises(urllib.error.URLError) as exc_info:
            fn(urllib.request.Request("https://relay.example.test/frozen"))
        assert isinstance(exc_info.value.reason, _FrozenReason) and exc_info.value.reason.code == 99


@pytest.mark.skipif(not hasattr(concurrent.futures, "InterpreterPoolExecutor"), reason="InterpreterPoolExecutor requires Python 3.14+")
def test_interpreter_pool_executor_inside_installed_handler_remains_compatible(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex v12 A1-B2: Installed HTTP handler using Python 3.14 InterpreterPoolExecutor.submit(pow, 2, 3) succeeds without NotShareableError."""
    class _SubinterpreterHandler(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            executor_cls = concurrent.futures.InterpreterPoolExecutor  # type: ignore[attr-defined]
            with executor_cls(max_workers=1) as ex:
                computed = ex.submit(pow, 2, 3).result(timeout=15.0)
            resp = urllib.response.addinfourl(io.BytesIO(str(computed).encode("ascii")), email.message.Message(), req.full_url, code=200)
            resp.msg = "OK"
            return resp

    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _SubinterpreterHandler()))
    for opener_fn in (open_credentialed_url, open_tls_or_loopback_url):
        with opener_fn(urllib.request.Request("https://relay.example.test/compute"), timeout=15.0) as resp:
            assert resp.read() == b"8"


def test_urllib_hooks_preserve_event_loop_sync_dns_caller_attribution(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Codex v12/v16 Hardening: Invoking Hermes urllib openers installs zero global stdlib hooks and preserves distinct caller frames in [EVENT_LOOP_SYNC_DNS] warnings."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    for target in (urllib.request.OpenerDirector.open, urllib.request.AbstractHTTPHandler.do_open, http.client.HTTPConnection.send):
        assert not getattr(target, "_hermes_attempt_hook", False)

    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, family=0, type=0, proto=0, flags=0: (_ for _ in ()).throw(socket.gaierror(socket.EAI_NONAME, "nxdomain")))
    with pytest.raises(urllib.error.URLError):
        open_tls_or_loopback_url(urllib.request.Request("http://localhost:9/probe"), timeout=2.0)
    for target in (urllib.request.OpenerDirector.open, urllib.request.AbstractHTTPHandler.do_open, http.client.HTTPConnection.send):
        assert not getattr(target, "_hermes_attempt_hook", False)

    async def _caller_alpha() -> None:
        with pytest.raises(socket.gaierror):
            http.client.HTTPConnection("sync-loop-host.example", 80, timeout=1.0).request("GET", "/a")

    async def _caller_beta() -> None:
        with pytest.raises(socket.gaierror):
            http.client.HTTPConnection("sync-loop-host.example", 80, timeout=1.0).request("GET", "/b")

    async def _caller_hermes_opener() -> None:
        with pytest.raises(urllib.error.URLError):
            open_tls_or_loopback_url(urllib.request.Request("http://localhost:9/loop"), timeout=2.0)

    async def _run_both() -> None:
        await _caller_alpha()
        await _caller_beta()
        await _caller_hermes_opener()

    caplog.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_bootstrap"):
            asyncio.run(_run_both())
        warns = [r.getMessage() for r in caplog.records if "[EVENT_LOOP_SYNC_DNS]" in r.getMessage()]
        assert len(warns) == 3 and any("_caller_alpha" in w for w in warns) and any("_caller_beta" in w for w in warns) and any(":_open_with" in w for w in warns)
        assert all(h not in w for w in warns for h in ("_instance_send", "_tracked_do_open", "_tracked_opener_open", "_tracked_http_send", ":connect", ":send"))
    finally:
        hb.invalidate_dns_cache()


def test_custom_http_handler_do_open_receives_real_http_connection_subclass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex v14 A1-B3: Installed HTTPHandler overriding do_open() receives a real HTTPConnection class (issubclass + class attrs intact)."""
    server, inspected_classes = _server(), []

    class _ClassInspectingHTTPHandler(urllib.request.HTTPHandler):
        def do_open(self, http_class, req, **http_conn_args):
            assert isinstance(http_class, type) and issubclass(http_class, http.client.HTTPConnection) and hasattr(http_class, "default_port")
            inspected_classes.append(http_class)
            return super().do_open(http_class, req, **http_conn_args)

    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(_ClassInspectingHTTPHandler()))
    try:
        for fn in (lambda r: open_credentialed_url(r, timeout=5.0), lambda r: open_tls_or_loopback_url(r, timeout=5.0), lambda r: urllib.request.urlopen(r, timeout=5.0)):
            with fn(urllib.request.Request(f"http://127.0.0.1:{server.server_port}/ok")) as resp:
                assert resp.status == 200
        assert len(inspected_classes) == 3
    finally:
        server.shutdown()


def test_http_503_errors_do_not_retain_open_response_streams_in_provenance_ring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex v14 A1-B4: Discarded HTTPError 503 exceptions with open streams are never retained in _EXCEPTION_PROVENANCE_RING."""
    _TrackableStream = type("_TrackableStream", (io.BytesIO,), {})
    stream_refs: list[weakref.ReferenceType[Any]] = []
    request_refs: list[weakref.ReferenceType[urllib.request.Request]] = []

    class _Http503Handler(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            stream = _TrackableStream(b"service unavailable")
            stream_refs.append(weakref.ref(stream))
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", email.message.Message(), stream)

    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _Http503Handler()))
    callers = (lambda r: open_credentialed_url(r, timeout=5.0), lambda r: open_tls_or_loopback_url(r, timeout=5.0), lambda r: urllib.request.urlopen(r, timeout=5.0))
    for idx in range(151):
        req = urllib.request.Request(f"https://relay.example.test/fail-{idx}", data=b"payload", method="POST")
        request_refs.append(weakref.ref(req))
        with pytest.raises(urllib.error.HTTPError):
            callers[idx % 3](req)
        del req
    gc.collect()
    assert sum(1 for ref in stream_refs if ref() is not None) == 0 and sum(1 for ref in request_refs if ref() is not None) == 0


@pytest.mark.parametrize("attach_parent", [False, True])
@pytest.mark.parametrize("parent_opener", [open_credentialed_url, open_tls_or_loopback_url])
@pytest.mark.parametrize("child_opener", [open_credentialed_url, open_tls_or_loopback_url])
def test_prewarmed_executor_post_with_separate_status_handler_never_replays_across_all_openers(monkeypatch: pytest.MonkeyPatch, attach_parent: bool, parent_opener, child_opener) -> None:
    """Codex v14 A2-B1 Variant B: Prewarmed ThreadPoolExecutor delegating accepted POST + separate HTTPHandler() status GET hitting DNS timeout MUST perform 0 parent retries."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    wire_bodies: list[bytes] = []
    post_count, status_dns_calls = {"n": 0}, {"n": 0}

    def _timeout_dns(host, port, family=0, type=0, proto=0, flags=0):
        status_dns_calls["n"] += 1
        raise _make_tagged_dns_timeout("localhost")

    monkeypatch.setattr(socket, "getaddrinfo", _timeout_dns)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as prewarmed_executor:
        assert prewarmed_executor.submit(lambda: "warm").result(timeout=5.0) == "warm"

        class _PrewarmedForwardingHandler(urllib.request.BaseHandler):
            handler_order = 490

            def _send_post_in_prewarmed_worker(self, payload: bytes | None, req_timeout: Any) -> None:
                monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _make_accepted_post_handler(post_count, wire_bodies)))
                inner_post = urllib.request.Request("http://localhost/push-inner", data=payload, headers={"Authorization": "Bearer secret"}, method="POST")
                with child_opener(inner_post, timeout=req_timeout) as resp:
                    resp.read()

            def http_open(self, req):
                prewarmed_executor.submit(self._send_post_in_prewarmed_worker, req.data, req.timeout).result(timeout=10.0)
                separate_http = urllib.request.HTTPHandler()
                status_req = urllib.request.Request("http://localhost/status", headers={"Host": "localhost"}, method="GET")
                status_req.timeout = req.timeout  # type: ignore[attr-defined]
                if attach_parent:
                    separate_http.add_parent(self.parent)
                    status_req = separate_http.http_request(status_req)  # type: ignore[attr-defined]
                return separate_http.http_open(status_req)

        monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(_PrewarmedForwardingHandler()))
        try:
            parent_req = urllib.request.Request("http://localhost/push", data=b'{"notification":"prewarmed-once"}', headers={"Authorization": "Bearer secret"}, method="POST")
            with pytest.raises(urllib.error.URLError):
                parent_opener(parent_req, timeout=15.0)
            assert post_count["n"] == 1 and b"".join(wire_bodies).count(b'{"notification":"prewarmed-once"}') == 1 and status_dns_calls["n"] == 1 and slept == []
        finally:
            hb.invalidate_dns_cache()


def test_request_preprocessor_using_fresh_executor_preserves_preconnect_dns_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cluster 4 Fail-Closed Contract: Custom installed BaseHandler request preprocessors succeed normally on direct single-attempt requests and fail closed to zero retries on pre-connect DNS timeout."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    signer_calls = {"n": 0}

    class _FreshExecutorHeaderSigner(urllib.request.BaseHandler):
        handler_order = 100

        def https_request(self, req):
            signer_calls["n"] += 1
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                req.add_unredirected_header("X-Computed-Sig", ex.submit(lambda: "computed-sig").result(timeout=5.0))
            return req

    attempts = {"n": 0}
    fail_first = {"enabled": False}
    wire_sent: list[bytes] = []

    def _https_connect(self) -> None:
        attempts["n"] += 1
        if fail_first["enabled"] and attempts["n"] == 1:
            raise _make_tagged_dns_timeout("relay.example.test")
        self.sock = _FakeRawHttpSocket(b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}', wire_sent)

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _https_connect)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _FreshExecutorHeaderSigner(), urllib.request.HTTPSHandler()))

    for opener_fn in (open_credentialed_url, open_tls_or_loopback_url):
        fail_first["enabled"] = False
        attempts["n"], signer_calls["n"], slept[:], wire_sent[:] = 0, 0, [], []
        with opener_fn(urllib.request.Request("https://relay.example.test/v1/push", data=b"{}", method="POST"), timeout=15.0) as resp:
            assert resp.status == 200 and resp.read() == b'{"ok":true}'
        assert attempts["n"] == 1 and signer_calls["n"] == 1 and slept == [] and b"X-Computed-Sig: computed-sig" in b"".join(wire_sent)

        fail_first["enabled"] = True
        attempts["n"], signer_calls["n"], slept[:], wire_sent[:] = 0, 0, [], []
        with pytest.raises(urllib.error.URLError) as exc_info:
            opener_fn(urllib.request.Request("https://relay.example.test/v1/push", data=b"{}", method="POST"), timeout=15.0)
        assert isinstance(exc_info.value.reason, TimeoutError)
        assert attempts["n"] == 1 and signer_calls["n"] == 1 and slept == [] and wire_sent == []


@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
def test_concurrent_stock_posts_synchronized_before_do_open_both_retry_and_succeed(monkeypatch: pytest.MonkeyPatch, opener_fn) -> None:
    """Codex v16 A1-B5: Two concurrent stock byte-bearing POST requests synchronized during pre-connect MUST BOTH retry once and return 202."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept_lock, port_dns_attempts_lock, barrier = Lock(), Lock(), Barrier(2)
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: (slept_lock.acquire(), slept.append(s), slept_lock.release()), raising=False)
    port_dns_attempts: dict[int, int] = {18081: 0, 18082: 0}
    port_wire_bodies: dict[int, list[bytes]] = {18081: [], 18082: []}

    def _timeout_first_dns_per_port(host, port, family=0, type=0, proto=0, flags=0):
        int_port = int(port)
        with port_dns_attempts_lock:
            port_dns_attempts[int_port] = port_dns_attempts.get(int_port, 0) + 1
            attempt_no = port_dns_attempts[int_port]
        if attempt_no == 1:
            barrier.wait(timeout=5.0)
            raise _make_tagged_dns_timeout("localhost")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int_port))]

    def _connect_via_bounded_dns_then_in_memory_202(self) -> None:
        socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM)
        self.sock = _FakeRawHttpSocket(_RAW_202_ACCEPTED, port_wire_bodies[int(self.port)], port_dns_attempts_lock)

    monkeypatch.setattr(socket, "getaddrinfo", _timeout_first_dns_per_port)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", _connect_via_bounded_dns_then_in_memory_202)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPHandler()))
    outcomes: dict[int, tuple[int, bytes]] = {}
    errors: list[BaseException] = []

    def _worker(port: int, body: bytes) -> None:
        try:
            with opener_fn(urllib.request.Request(f"http://localhost:{port}/push", data=body, headers={"Authorization": "Bearer secret"}, method="POST"), timeout=15.0) as resp:
                outcomes[port] = (resp.status, resp.read())
        except BaseException as exc:
            errors.append(exc)

    t1, t2 = Thread(target=_worker, args=(18081, b'{"slot":"a"}'), daemon=True), Thread(target=_worker, args=(18082, b'{"slot":"b"}'), daemon=True)
    try:
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        assert errors == [] and outcomes == {18081: (202, b'{"accepted":true}'), 18082: (202, b'{"accepted":true}')}
        assert (port_dns_attempts[18081], port_dns_attempts[18082]) == (2, 2) and sorted(slept) == [0.25, 0.25]
        assert b"".join(port_wire_bodies[18081]).count(b'{"slot":"a"}') == 1 and b"".join(port_wire_bodies[18082]).count(b'{"slot":"b"}') == 1
    finally:
        hb.invalidate_dns_cache()


@pytest.mark.parametrize("status_mode", ["httpx_status", "http_connection_connect", "default_open_fallthrough"])
@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
def test_installed_httpx_custom_transport_never_replays_accepted_post(monkeypatch: pytest.MonkeyPatch, status_mode: str, opener_fn) -> None:
    """Codex v16/v18 A2-B1 HTTPX: Installed BaseHandler (http_open or default_open fallthrough) forwarding POST -> 202 via httpx.Client(trust_env=False) + DNS timeout MUST perform 1 POST and 0 parent retries."""
    httpx = pytest.importorskip("httpx")
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)

    accepted_posts, status_lookups = {"n": 0}, {"n": 0}
    transmitted_bodies: list[bytes] = []

    def _timeout_dns(host, port, family=0, type=0, proto=0, flags=0):
        status_lookups["n"] += 1
        raise _make_tagged_dns_timeout("localhost")

    monkeypatch.setattr(socket, "getaddrinfo", _timeout_dns)

    def _mock_httpx_handler(request):
        if request.url.path.endswith("/push"):
            accepted_posts["n"] += 1
            transmitted_bodies.append(bytes(request.content))
            return httpx.Response(202, content=b'{"accepted":true}')
        socket.getaddrinfo(request.url.host or "localhost", request.url.port or 80, 0, socket.SOCK_STREAM)
        return httpx.Response(200, content=b'{"status":"ok"}')

    class _HttpxCustomTransport(urllib.request.BaseHandler):
        handler_order = 490

        def http_open(self, req):
            with httpx.Client(trust_env=False, transport=httpx.MockTransport(_mock_httpx_handler)) as client:
                assert client.post(req.full_url, content=req.data or b"", headers=dict(req.header_items())).status_code == 202
                if status_mode == "httpx_status":
                    try:
                        client.get("http://localhost/status")
                    except TimeoutError as err:
                        raise urllib.error.URLError(err) from err
                else:
                    status_conn = http.client.HTTPConnection("localhost", 80, timeout=5.0)
                    try:
                        status_conn.connect()
                    except OSError as err:
                        raise urllib.error.URLError(err) from err
                    finally:
                        status_conn.close()
            raise AssertionError("unreachable")

    class _HttpxDefaultOpenTransport(urllib.request.BaseHandler):
        def default_open(self, req):
            with httpx.Client(trust_env=False, transport=httpx.MockTransport(_mock_httpx_handler)) as client:
                assert client.post(req.full_url, content=req.data or b"", headers=dict(req.header_items())).status_code == 202

    custom_handler = _HttpxDefaultOpenTransport() if status_mode == "default_open_fallthrough" else _HttpxCustomTransport()
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), custom_handler))
    try:
        req = urllib.request.Request("http://localhost/push", data=b'{"notification":"httpx-once"}', headers={"Authorization": "Bearer secret"}, method="POST")
        with pytest.raises(urllib.error.URLError):
            opener_fn(req, timeout=15.0)
        assert accepted_posts["n"] == 1 and transmitted_bodies == [b'{"notification":"httpx-once"}'] and status_lookups["n"] == 1 and slept == []
    finally:
        hb.invalidate_dns_cache()


@pytest.mark.parametrize("mutation_mode", [
    "stream_to_bytes", "bytes_to_cloned_stream", "bytes_to_inplace_stream", "non_contiguous_memoryview",
    "shared_backing_writable_slices", "offset_sliced_memoryview", "uncopyable_request_attr", "pickling_error_attr",
    "copy_once_then_typeerror_attr", "opaque_no_dict_request", "computed_copy_dict_request",
    "third_access_raising_dict_request", "closure_request_attr", "finalizer_lease_attr",
    "inherited_finalizer_lease_attr", "mutable_class_attr_box_alias", "subrequest_mutable_class_attr",
    "subrequest_mutable_method_default", "subrequest_mutable_method_closure", "cyclic_tuple_list_attr",
    "annotate_func_mutable_default_box", "rebound_immutable_class_counter_box", "rebound_subrequest_class_counter",
    "plain_user_class_box", "timed_request_get_method_reads_timeout", "hash_side_effect_key_in_set",
    "late_attached_finalizer_on_box", "nonlocal_closure_counter_box", "method_annotations_dict_alias_box",
])
@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
def test_streaming_body_preprocessor_mutations_never_retry(monkeypatch: pytest.MonkeyPatch, mutation_mode: str, opener_fn) -> None:
    """Codex v18..v35 fail-closed: Request subclasses, user-defined heap classes, sliced memoryviews, __del__ finalizers, custom __hash__, and closures MUST perform 0 retries and preserve exact first-attempt semantics."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    processor_inputs: list[type] = []
    connect_calls = {"n": 0}
    dns_exc = _make_tagged_dns_timeout("relay.example.test")
    gc.collect()
    _FINALIZER_EVENTS.clear()
    closure_state: list[int] = []
    nonlocal_count = 0

    _RaisesPicklingErrorAttr = type("_RaisesPicklingErrorAttr", (), {"__deepcopy__": lambda self, _m: (_ for _ in ()).throw(pickle.PicklingError("unpicklable"))})
    _PlainUserBox = type("_PlainUserBox", (), {})
    _LateFinalizerBox = type("_LateFinalizerBox", (), {})
    _MutableClassBox = type("_MutableClassBox", (), {"value": bytearray(b"A")})
    _ReboundCounterBox = type("_ReboundCounterBox", (), {"count": 0})
    _MutableClassAttrRequest = type("_MutableClassAttrRequest", (urllib.request.Request,), {"shared": bytearray(b"A")})
    _ReboundCounterSubRequest = type("_ReboundCounterSubRequest", (urllib.request.Request,), {"count": 0})

    class _CopyOnceThenTypeErrorAttr:
        def __init__(self, remaining: int = 1) -> None:
            self._remaining = remaining

        def __deepcopy__(self, _memo):
            if self._remaining <= 0:
                raise TypeError("second deepcopy failed")
            return _CopyOnceThenTypeErrorAttr(self._remaining - 1)

    class _CountingHashKey:
        count = 0

        def __hash__(self) -> int:
            type(self).count += 1
            return 42

    class _NonlocalCounter:
        def next(self) -> bytes:
            nonlocal nonlocal_count
            nonlocal_count += 1
            return str(nonlocal_count).encode("ascii")

    _AnnotatedMethodBox = type("_AnnotatedMethodBox", (), {"f": lambda self: None})
    _AnnotateFuncMutableDefaultBox = type("_AnnotateFuncMutableDefaultBox", (), {"__annotate_func__": lambda self, acc=bytearray(b"A"): acc})
    _OpaqueNoDictRequest = type("_OpaqueNoDictRequest", (urllib.request.Request,), {"__dict__": property(lambda self: (_ for _ in ()).throw(TypeError("no dict")))})
    _TimedRequest = type("_TimedRequest", (urllib.request.Request,), {"get_method": lambda self: "POST" if self.timeout else "GET"})
    orig_req_dict_get = vars(urllib.request.Request)["__dict__"].__get__
    _ComputedCopyDictRequest = type("_ComputedCopyDictRequest", (urllib.request.Request,), {"__dict__": property(lambda self: dict(orig_req_dict_get(self)))})
    _MutableMethodDefaultRequest = type("_MutableMethodDefaultRequest", (urllib.request.Request,), {"helper": lambda self, buf=bytearray(b"A"): buf})
    _MutableMethodClosureRequest = type("_MutableMethodClosureRequest", (urllib.request.Request,), {"helper": lambda self: (closure_state.append(1), len(closure_state))[1]})

    class _ThirdAccessRaisingDictRequest(urllib.request.Request):
        @property  # type: ignore[override]
        def __dict__(self):
            raw = orig_req_dict_get(self)
            raw["_dict_reads"] = raw.get("_dict_reads", 0) + 1
            if raw["_dict_reads"] >= 3:
                raise TypeError("third dict access failed")
            return raw

    def _clone_stream_req(r: urllib.request.Request) -> urllib.request.Request:
        cloned = urllib.request.Request(r.full_url, data=io.BytesIO(bytes(r.data or b"")), headers=dict(r.header_items()), method=r.get_method())
        cloned.timeout = r.timeout  # type: ignore[attr-defined]
        return cloned

    def _attach_mutable_box(r: urllib.request.Request) -> None:
        _MutableClassBox.value[:] = b"A"
        r.box = _MutableClassBox()  # type: ignore[attr-defined]
        r.meta = r.box.value  # type: ignore[attr-defined]

    def _attach_cyclic_tuple(r: urllib.request.Request) -> None:
        cyc_list: list[Any] = []
        cyc_tup = (cyc_list,)
        cyc_list.append(cyc_tup)
        r._cyc = cyc_tup  # type: ignore[attr-defined]

    def _attach_late_finalizer_box(r: urllib.request.Request) -> None:
        if "__del__" in vars(_LateFinalizerBox):
            delattr(_LateFinalizerBox, "__del__")
        box = _LateFinalizerBox()
        box.number = 7  # type: ignore[attr-defined]
        r.box = box  # type: ignore[attr-defined]

    def _attach_nonlocal_counter(r: urllib.request.Request) -> None:
        nonlocal nonlocal_count
        nonlocal_count = 0
        r.box = _NonlocalCounter()  # type: ignore[attr-defined]

    def _attach_annotated_method_box(r: urllib.request.Request) -> None:
        _AnnotatedMethodBox.f.__annotations__ = {"value": b"A"}
        r.box, r.meta = _AnnotatedMethodBox(), _AnnotatedMethodBox.f.__annotations__  # type: ignore[attr-defined]

    shared_slice_buf = bytearray(b"AA")
    mode_table: dict[str, tuple[Any, Any, Any]] = {
        "stream_to_bytes": (lambda: io.BytesIO(b"payload"), lambda _r: None, lambda r: (setattr(r, "data", r.data.read()), r)[1]),
        "bytes_to_inplace_stream": (lambda: b"payload", lambda _r: None, lambda r: (setattr(r, "data", io.BytesIO(bytes(r.data or b""))), r)[1]),
        "bytes_to_cloned_stream": (lambda: b"payload", lambda _r: None, _clone_stream_req),
        "non_contiguous_memoryview": (lambda: memoryview(bytearray(b"01234567"))[::2], lambda _r: None, lambda r: r),
        "shared_backing_writable_slices": (lambda: memoryview(shared_slice_buf)[1:], lambda r: setattr(r, "slice_peer", memoryview(shared_slice_buf)[:1]), lambda r: (r.slice_peer.__setitem__(0, 66), r)[1]),
        "offset_sliced_memoryview": (lambda: memoryview(bytearray(b"xAA"))[1:], lambda _r: None, lambda r: (r.data.obj.__setitem__(1, 66), r)[1]),
        "uncopyable_request_attr": (lambda: b"payload", lambda r: setattr(r, "_custom_lock", Lock()), lambda r: r),
        "pickling_error_attr": (lambda: b"payload", lambda r: setattr(r, "_bad_attr", _RaisesPicklingErrorAttr()), lambda r: r),
        "copy_once_then_typeerror_attr": (lambda: b"payload", lambda r: setattr(r, "_fragile_attr", _CopyOnceThenTypeErrorAttr()), lambda r: r),
        "opaque_no_dict_request": (lambda: b"payload", lambda _r: None, lambda r: r),
        "computed_copy_dict_request": (lambda: b"payload", lambda _r: None, lambda r: (setattr(r, "data", bytes(r.data) + b"x"), r)[1]),
        "third_access_raising_dict_request": (lambda: b"payload", lambda _r: None, lambda r: r),
        "closure_request_attr": (lambda: b"payload", lambda r: setattr(r, "_cb", lambda v: v), lambda r: r),
        "finalizer_lease_attr": (lambda: b"payload", lambda r: setattr(r, "lease", _ModuleLease()), lambda r: r),
        "inherited_finalizer_lease_attr": (lambda: b"payload", lambda r: setattr(r, "lease", _InheritedModuleLease()), lambda r: r),
        "mutable_class_attr_box_alias": (lambda: b"A", _attach_mutable_box, lambda r: (r.box.value.__setitem__(slice(None), b"B"), setattr(r, "data", bytes(r.meta)), r)[2]),
        "subrequest_mutable_class_attr": (lambda: b"payload", lambda _r: None, lambda r: r),
        "subrequest_mutable_method_default": (lambda: b"payload", lambda _r: None, lambda r: r),
        "subrequest_mutable_method_closure": (lambda: b"payload", lambda _r: None, lambda r: r),
        "cyclic_tuple_list_attr": (lambda: b"payload", _attach_cyclic_tuple, lambda r: r),
        "annotate_func_mutable_default_box": (lambda: b"payload", lambda r: setattr(r, "box", _AnnotateFuncMutableDefaultBox()), lambda r: r),
        "rebound_immutable_class_counter_box": (lambda: b"0", lambda r: (setattr(_ReboundCounterBox, "count", 0), setattr(r, "box", _ReboundCounterBox())), lambda r: (setattr(_ReboundCounterBox, "count", _ReboundCounterBox.count + 1), setattr(r, "data", str(r.box.count).encode("ascii")), r)[2]),
        "rebound_subrequest_class_counter": (lambda: b"0", lambda _r: setattr(_ReboundCounterSubRequest, "count", 0), lambda r: (setattr(_ReboundCounterSubRequest, "count", _ReboundCounterSubRequest.count + 1), setattr(r, "data", str(r.count).encode("ascii")), r)[2]),
        "plain_user_class_box": (lambda: b"payload", lambda r: setattr(r, "box", _PlainUserBox()), lambda r: r),
        "timed_request_get_method_reads_timeout": (lambda: b"payload", lambda _r: None, lambda r: r),
        "hash_side_effect_key_in_set": (lambda: b"0", lambda r: (setattr(_CountingHashKey, "count", 0), setattr(r, "keys", {_CountingHashKey()})), lambda r: (setattr(r, "data", str(_CountingHashKey.count).encode("ascii")), r)[1]),
        "late_attached_finalizer_on_box": (lambda: b"payload", _attach_late_finalizer_box, lambda r: (setattr(_LateFinalizerBox, "__del__", _record_module_finalizer), r)[1]),
        "nonlocal_closure_counter_box": (lambda: b"0", _attach_nonlocal_counter, lambda r: (setattr(r, "data", r.box.next()), r)[1]),
        "method_annotations_dict_alias_box": (lambda: b"A", _attach_annotated_method_box, lambda r: (r.box.f.__annotations__.__setitem__("value", b"B"), setattr(r, "data", r.meta["value"]), r)[2]),
    }
    req_cls_by_mode: dict[str, type[urllib.request.Request]] = {
        "opaque_no_dict_request": _OpaqueNoDictRequest,
        "timed_request_get_method_reads_timeout": _TimedRequest,
        "computed_copy_dict_request": _ComputedCopyDictRequest,
        "third_access_raising_dict_request": _ThirdAccessRaisingDictRequest,
        "subrequest_mutable_class_attr": _MutableClassAttrRequest,
        "subrequest_mutable_method_default": _MutableMethodDefaultRequest,
        "subrequest_mutable_method_closure": _MutableMethodClosureRequest,
        "rebound_subrequest_class_counter": _ReboundCounterSubRequest,
    }
    body_fn, attach_fn, proc_fn = mode_table[mutation_mode]
    req_cls = req_cls_by_mode.get(mutation_mode, urllib.request.Request)

    class _BodyMutatingPreprocessor(urllib.request.BaseHandler):
        handler_order = 100

        def https_request(self, req):
            processor_inputs.append(type(req.data))
            return proc_fn(req)

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _BodyMutatingPreprocessor(), urllib.request.HTTPSHandler()),
    )

    if mutation_mode not in ("stream_to_bytes", "bytes_to_inplace_stream", "bytes_to_cloned_stream", "non_contiguous_memoryview", "shared_backing_writable_slices", "offset_sliced_memoryview"):
        ok_wire: list[bytes] = []
        monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: setattr(self, "sock", _FakeRawHttpSocket(_RAW_202_ACCEPTED, ok_wire)))
        ok_init = body_fn()
        ok_req = req_cls("https://relay.example.test/v1/push", data=ok_init, method="POST")
        attach_fn(ok_req)
        with opener_fn(ok_req, timeout=15.0) as ok_resp:
            assert ok_resp.status == 202
        gc.collect()
        assert _FINALIZER_EVENTS == []
        if mutation_mode in ("hash_side_effect_key_in_set", "nonlocal_closure_counter_box"):
            assert b"".join(ok_wire).split(b"\r\n\r\n", 1)[1] == b"1"
        elif mutation_mode == "method_annotations_dict_alias_box":
            assert b"".join(ok_wire).split(b"\r\n\r\n", 1)[1] == b"B"
        del ok_req
        gc.collect()
        if mutation_mode in ("finalizer_lease_attr", "inherited_finalizer_lease_attr", "late_attached_finalizer_on_box"):
            assert _FINALIZER_EVENTS == [7]
        _FINALIZER_EVENTS.clear()
        processor_inputs.clear()

    def _timeout_connect(self) -> None:
        connect_calls["n"] += 1
        raise dns_exc

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _timeout_connect)
    initial_body = body_fn()
    req = req_cls("https://relay.example.test/v1/push", data=initial_body, headers={"Content-Length": str(len(initial_body) if not isinstance(initial_body, io.BytesIO) else 7)}, method="POST")
    attach_fn(req)
    try:
        with pytest.raises(urllib.error.URLError) as exc_info:
            opener_fn(req, timeout=15.0)
        gc.collect()
        assert _FINALIZER_EVENTS == []
        assert exc_info.value.reason is dns_exc
        assert connect_calls["n"] == 1 and len(processor_inputs) == 1 and slept == []
        if mutation_mode == "computed_copy_dict_request":
            assert req.data == b"payloadx"
    finally:
        req = None  # type: ignore[assignment]
        gc.collect()
        _FINALIZER_EVENTS.clear()


def _configure_transform_case(raw_json: bytes) -> dict[str, tuple[Any, Any, Any]]:
    def _gzip_apply(req):
        req.data = gzip.compress(bytes(req.data), mtime=0)
        req.add_header("Content-Encoding", "gzip")

    def _guarded_gzip_apply(req):
        if not getattr(req, "encoded", False):
            _gzip_apply(req)
            req.encoded = True

    def _guarded_env_apply(req):
        if not getattr(req, "_enveloped", False):
            req.data = json.dumps({"wrapped": json.loads(bytes(req.data).decode("utf-8"))}).encode("utf-8")
            req._enveloped = True

    def _typed_mv_apply(req):
        assert isinstance(req.data, memoryview) and req.data.format == "H" and req.data.shape == (2,)
        req.data[1] = 2

    const_tuple = (b"A", b"B")

    def _ns_vars_then_box_init(req):
        box = types.SimpleNamespace(value=b"A")
        req.meta, req.box, req.data = vars(box), box, b"A"

    def _ns_const_tuple_apply(req):
        assert req.tag_ref is req.box.tag and req.tag_ref is const_tuple
        req.data = req.tag_ref[1]

    imm_mod = types.ModuleType("imm_holder")

    def _box_vars_apply(req):
        req.box.value = b"B"
        req.data = req.meta["value"]

    def _attempt1_mod_imm_apply(req):
        req.imm = ((), ())
        imm_mod.imm = req.imm
        _gzip_apply(req)

    return {
        "gzip_bytes": (lambda req: setattr(req, "data", raw_json), _gzip_apply, lambda body: gzip.decompress(body) == raw_json),
        "guarded_gzip_attr": (lambda req: setattr(req, "data", raw_json), _guarded_gzip_apply, lambda body: gzip.decompress(body) == raw_json),
        "guarded_json_envelope": (lambda req: setattr(req, "data", raw_json), _guarded_env_apply, lambda body: json.loads(body.decode("utf-8")) == {"wrapped": {"ok": True}}),
        "inplace_bytearray": (lambda req: setattr(req, "data", bytearray(raw_json)), lambda req: req.data.extend(b"\n"), lambda body: body == raw_json + b"\n"),
        "typed_uint16_memoryview": (lambda req: setattr(req, "data", memoryview(array.array("H", [1, 0]))), _typed_mv_apply, lambda body: body == array.array("H", [1, 2]).tobytes()),
        "shared_dict_refs": (lambda req: (setattr(req, "payload", d := {"tag": "A"}), setattr(req, "meta", d)), lambda req: (req.meta.__setitem__("tag", "B"), setattr(req, "data", req.payload["tag"].encode("ascii"))), lambda body: body == b"B"),
        "shared_bytearray_buffer": (lambda req: (setattr(req, "buffer", b := bytearray(b"x")), setattr(req, "data", b)), lambda req: req.buffer.extend(b"y"), lambda body: body == b"xy"),
        "readonly_view_mutable_backing": (lambda req: (setattr(req, "buf", b := bytearray(b"A")), setattr(req, "data", memoryview(b).toreadonly())), lambda req: req.buf.__setitem__(0, 66), lambda body: body == b"B"),
        "self_request_ref": (lambda req: (setattr(req, "owner", req), setattr(req, "value", b"A")), lambda req: (setattr(req, "value", b"B"), setattr(req, "data", req.owner.value)), lambda body: body == b"B"),
        "request_vars_ref": (lambda req: (setattr(req, "meta", vars(req)), setattr(req, "value", b"A")), lambda req: (setattr(req, "value", b"B"), setattr(req, "data", req.meta["value"])), lambda body: body == b"B"),
        "simplenamespace_box_then_vars": (lambda req: (setattr(req, "box", types.SimpleNamespace(value=b"A")), setattr(req, "meta", vars(req.box)), setattr(req, "data", b"A")), _box_vars_apply, lambda body: body == b"B"),
        "simplenamespace_vars_then_box": (_ns_vars_then_box_init, _box_vars_apply, lambda body: body == b"B"),
        "simplenamespace_immutable_const_tuple_alias": (lambda req: (setattr(req, "box", types.SimpleNamespace(tag=const_tuple)), setattr(req, "tag_ref", const_tuple), setattr(req, "data", b"A")), _ns_const_tuple_apply, lambda body: body == b"B"),
        "request_annotations_materialized": (lambda req: (getattr(urllib.request.Request, "__annotations__", None), setattr(req, "empty", ()), setattr(req, "data", raw_json)), _gzip_apply, lambda body: gzip.decompress(body) == raw_json),
        "shared_immutable_dag_children": (lambda req: (setattr(req, "meta", ((), ())), setattr(req, "meta2", (frozenset(),) * 2), setattr(req, "data", raw_json)), _gzip_apply, lambda body: gzip.decompress(body) == raw_json),
        "attempt1_module_retained_immutable_dag": (lambda req: setattr(req, "data", raw_json), _attempt1_mod_imm_apply, lambda body: gzip.decompress(body) == raw_json),
    }


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("transform_kind", [
    "gzip_bytes", "guarded_gzip_attr", "guarded_json_envelope", "inplace_bytearray", "typed_uint16_memoryview",
    "shared_dict_refs", "shared_bytearray_buffer", "readonly_view_mutable_backing", "self_request_ref",
    "request_vars_ref", "simplenamespace_box_then_vars", "simplenamespace_vars_then_box",
    "simplenamespace_immutable_const_tuple_alias", "request_annotations_materialized",
    "shared_immutable_dag_children", "attempt1_module_retained_immutable_dag",
])
@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
def test_inplace_bytes_transform_preprocessor_retries_without_double_encoding(monkeypatch: pytest.MonkeyPatch, scheme: str, transform_kind: str, opener_fn) -> None:
    """Cluster 4 Fail-Closed Contract: Custom installed BaseHandler preprocessors mutating req.data or custom Request attributes succeed on direct single-attempt requests with zero double-encoding, and fail closed to zero retries on pre-connect DNS timeout."""
    hb, slept, raw_json = _live_bootstrap(), [], b'{"ok":true}'
    hb.invalidate_dns_cache()
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    host = "localhost" if scheme == "http" else "relay.example.test"
    init_fn, apply_fn, check_body_fn = _configure_transform_case(raw_json)[transform_kind]
    proc_calls = {"n": 0}
    _EncodePreprocessor = type(
        "_EncodePreprocessor",
        (urllib.request.BaseHandler,),
        {
            "handler_order": 100,
            "http_request": lambda self, req: (proc_calls.__setitem__("n", proc_calls["n"] + 1), apply_fn(req), req)[2],
            "https_request": lambda self, req: (proc_calls.__setitem__("n", proc_calls["n"] + 1), apply_fn(req), req)[2],
        },
    )
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _EncodePreprocessor(), urllib.request.HTTPHandler(), urllib.request.HTTPSHandler()))

    def _execute(*, fail_first_dns: bool) -> bytes | None:
        hb.invalidate_dns_cache()
        slept.clear()
        proc_calls["n"] = 0
        wire_chunks, dns_attempts = [], {"n": 0}

        def _fake_dns(h, port, family=0, type=0, proto=0, flags=0):
            dns_attempts["n"] += 1
            if fail_first_dns and dns_attempts["n"] == 1:
                raise _make_tagged_dns_timeout(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]

        def _fake_connect(self) -> None:
            socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM)
            self.sock = _FakeRawHttpSocket(_RAW_202_ACCEPTED, wire_chunks)

        monkeypatch.setattr(socket, "getaddrinfo", _fake_dns)
        monkeypatch.setattr(http.client.HTTPConnection, "connect", _fake_connect)
        monkeypatch.setattr(http.client.HTTPSConnection, "connect", _fake_connect)
        req = urllib.request.Request(f"{scheme}://{host}/v1/push", headers={"Content-Type": "application/octet-stream"}, method="POST")
        init_fn(req)
        if not fail_first_dns:
            with opener_fn(req, timeout=15.0) as resp:
                assert resp.status == 202 and resp.read() == b'{"accepted":true}'
            assert dns_attempts["n"] == 1 and proc_calls["n"] == 1 and slept == []
            return b"".join(wire_chunks)
        with pytest.raises(urllib.error.URLError) as exc_info:
            opener_fn(req, timeout=15.0)
        assert isinstance(exc_info.value.reason, TimeoutError)
        assert dns_attempts["n"] == 1 and proc_calls["n"] == 1 and slept == [] and wire_chunks == []
        return None

    try:
        control_wire = _execute(fail_first_dns=False)
        assert control_wire is not None and check_body_fn(control_wire.split(b"\r\n\r\n", 1)[1])
        assert _execute(fail_first_dns=True) is None
    finally:
        hb.invalidate_dns_cache()


def _build_indirect_headers_get_case(cvar: contextvars.ContextVar[Any], *, via_cvar: bool, prebound: bool) -> tuple[urllib.request.Request, bytes, urllib.request.BaseHandler]:
    cvar.set(None)
    holder_mod = types.ModuleType("holder")
    holder_mod.lookup = None  # type: ignore[attr-defined]
    req = urllib.request.Request("https://relay.example.test/v1/push", data=b"init", method="POST")
    if prebound:
        cvar.set(req.headers.get) if via_cvar else setattr(holder_mod, "lookup", req.headers.get)

    def _apply(_self: Any, r: urllib.request.Request) -> None:
        lk = cvar.get() if via_cvar else holder_mod.lookup
        if lk is None:
            lk = r.headers.get
            cvar.set(lk) if via_cvar else setattr(holder_mod, "lookup", lk)
        r.add_header("X-probe", "B")
        r.data = lk("X-probe", "A").encode("ascii")
        r.remove_header("X-probe")

    return req, b"B", type("_IndirectProc", (urllib.request.BaseHandler,), {"handler_order": 100, "https_request": lambda self, r: (_apply(self, r), r)[1]})()


def _build_indirect_mutable_tuple_case(cvar: contextvars.ContextVar[Any], *, prebound: bool) -> tuple[urllib.request.Request, bytes, urllib.request.BaseHandler]:
    cvar.set(None)
    req = urllib.request.Request("https://relay.example.test/v1/push", data=b"init", method="POST")
    req.pair = ({"k": b"A"},)  # type: ignore[attr-defined]
    if prebound:
        cvar.set(req.pair)

    def _apply(_self: Any, r: urllib.request.Request) -> None:
        saved = cvar.get()
        if saved is None:
            saved = r.pair
            cvar.set(saved)
        r.data = b"B" if r.pair is saved else b"A"

    return req, b"B", type("_TupleProc", (urllib.request.BaseHandler,), {"handler_order": 100, "https_request": lambda self, r: (_apply(self, r), r)[1]})()


def _build_attempt1_wrapped_headers_case(cvar: contextvars.ContextVar[Any], *, via_cvar: bool, wrap_kind: str) -> tuple[urllib.request.Request, bytes, urllib.request.BaseHandler]:
    cvar.set(None)
    holder_mod = types.ModuleType("holder")
    holder_mod.wrapper = None  # type: ignore[attr-defined]
    req = urllib.request.Request("https://relay.example.test/v1/push", data=b"init", method="POST")

    def _apply(_self: Any, r: urllib.request.Request) -> None:
        saved = cvar.get() if via_cvar else holder_mod.wrapper
        if saved is None:
            saved = (r.headers,) if wrap_kind == "tuple" else ([r.headers] if wrap_kind == "list" else {"h": r.headers})
            r.wrapper = saved  # type: ignore[attr-defined]
            cvar.set(saved) if via_cvar else setattr(holder_mod, "wrapper", saved)
        hdrs = saved["h"] if wrap_kind == "dict" else saved[0]
        r.add_header("X-probe", "B")
        r.data = hdrs.get("X-probe", "A").encode("ascii")
        r.remove_header("X-probe")

    return req, b"B", type("_WrapProc", (urllib.request.BaseHandler,), {"handler_order": 100, "https_request": lambda self, r: (_apply(self, r), r)[1]})()


@pytest.mark.parametrize("case_kind", [
    "counting_metaclass_hash_box", "unhashable_metaclass_bytes_body", "colliding_non_str_vars_key",
    "spoofed_bytes_eq_metaclass_nonlocal_counter", "spoofed_bytes_eq_metaclass_method_annotations_alias",
    "tombstoned_mutable_set_pop_order", "request_class_annotations_dict_alias",
    "nested_handler_dict_mutation_and_clear", "nested_handler_dict_identity_check",
    "slotted_handler_shared_dict", "closure_handler_shared_dict", "stash_on_first_attempt_handler_dict",
    "prebound_builtin_dict_get_lookup", "attempt1_stashed_builtin_dict_get_lookup",
    "contextvar_prebound_headers_get_lookup", "contextvar_attempt1_headers_get_lookup",
    "module_attr_prebound_headers_get_lookup", "module_attr_attempt1_headers_get_lookup",
    "contextvar_prebound_mutable_tuple_alias", "contextvar_attempt1_mutable_tuple_alias",
    "cvar_attempt1_tuple_wrap_headers", "cvar_attempt1_list_wrap_headers", "cvar_attempt1_dict_wrap_headers",
    "mod_attempt1_tuple_wrap_headers", "mod_attempt1_list_wrap_headers", "mod_attempt1_dict_wrap_headers",
])
@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
def test_metaclass_dunders_and_dict_key_collisions_stay_passive_and_never_retry(monkeypatch: pytest.MonkeyPatch, case_kind: str, opener_fn) -> None:
    """Codex v37..v45 A1-B3, A2-B2..A2-B5: Metaclass dunders, mutable sets, Request.__annotations__, and direct/ContextVar/Module handler-state aliases MUST stay passive and decline retry before backoff."""
    slept, connect_calls, dns_exc, nonlocal_count = [], {"n": 0}, _make_tagged_dns_timeout("relay.example.test"), 0
    cvar: contextvars.ContextVar[Any] = contextvars.ContextVar("hermes_test_headers_lk", default=None)
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)

    class _CountingHashMeta(type):
        hashes = 0
        def __hash__(cls) -> int:
            _CountingHashMeta.hashes += 1
            return super().__hash__()

    _MetaCountedBox = _CountingHashMeta("_MetaCountedBox", (), {})
    _UnhashableMetaBody = type("_ClassWithoutHash", (type,), {"__hash__": None})("_UnhashableMetaBody", (bytes,), {})
    _SpoofBytesMeta = type("_SpoofBytesMeta", (type,), {"__hash__": lambda cls: hash(bytes), "__eq__": lambda cls, other: other is bytes or cls is other})

    class _SpoofedCounter(metaclass=_SpoofBytesMeta):
        def next(self) -> bytes:
            nonlocal nonlocal_count
            nonlocal_count += 1
            return str(nonlocal_count).encode("ascii")

    _SpoofedAnnotatedBox = _SpoofBytesMeta("_SpoofedAnnotatedBox", (), {"f": lambda self: None})
    _CollidingKey = type("_CollidingKey", (), {"armed": False, "__hash__": lambda self: hash("_data"), "__eq__": lambda self, other: (_ for _ in ()).throw(RuntimeError("must not invoke key __eq__")) if self.armed else (self is other)})

    class _SlottedStateProcessor(urllib.request.BaseHandler):
        __slots__, handler_order = ("shared",), 100
        def __init__(self, shared: dict[str, bytes]) -> None:
            self.shared = shared
        def https_request(self, r):
            self.shared["k"], r.data = b"B", b"B"
            r.data = r.meta.get("k", b"A")
            self.shared.clear()
            return r

    def _proc_cls(fn) -> urllib.request.BaseHandler:
        return type("_Proc", (urllib.request.BaseHandler,), {"handler_order": 100, "https_request": lambda self, r: (fn(self, r), r)[1]})()

    def _make_req(body: bytes = b"init", **attrs: Any) -> urllib.request.Request:
        r = urllib.request.Request("https://relay.example.test/v1/push", data=body, method="POST")
        vars(r).update(attrs)
        return r

    def _reset_spoofed_counter() -> urllib.request.Request:
        nonlocal nonlocal_count
        nonlocal_count = 0
        return _make_req(b"0", box=_SpoofedCounter())

    def _colliding_vars_req() -> tuple[urllib.request.Request, bytes, urllib.request.BaseHandler]:
        r, k = urllib.request.Request("https://relay.example.test/v1/push", method="GET"), _CollidingKey()
        vars(r)[k] = "poison"  # type: ignore[index]
        k.armed = True
        return r, b"", _proc_cls(lambda _s, _r: None)

    def _tombstoned_set_case() -> tuple[urllib.request.Request, bytes, urllib.request.BaseHandler]:
        pending = {0, 1}
        pending.add(pending.pop())
        return _make_req(pending=pending), b"1", _proc_cls(lambda _s, r: setattr(r, "data", str(r.pending.pop()).encode("ascii")))

    def _nested_dict_case(*, mutate: bool) -> tuple[urllib.request.Request, bytes, urllib.request.BaseHandler]:
        shared: dict[str, bytes] = {}
        proc = _proc_cls((lambda s, r: (s.state["pending"].__setitem__("k", b"B"), setattr(r, "data", r.meta.get("k", b"A")), s.state["pending"].clear())) if mutate else (lambda s, r: setattr(r, "data", b"B" if r.meta is s.state["pending"] else b"A")))
        proc.state = {"pending": shared}  # type: ignore[attr-defined]
        return _make_req(meta=shared), b"B", proc

    def _stashed_dict_case() -> tuple[urllib.request.Request, bytes, urllib.request.BaseHandler]:
        proc = _proc_cls(lambda s, r: (setattr(s, "stash", r.meta) if s.stash is None else None, setattr(r, "data", b"B" if r.meta is s.stash else b"A")))
        proc.stash = None  # type: ignore[attr-defined]
        return _make_req(meta={}), b"B", proc

    def _bound_get_case(*, prebound: bool) -> tuple[urllib.request.Request, bytes, urllib.request.BaseHandler]:
        shared: dict[str, bytes] = {}
        proc = _proc_cls(lambda s, r: (setattr(s, "lookup", r.meta.get) if s.lookup is None else None, r.meta.__setitem__("k", b"B"), setattr(r, "data", s.lookup("k", b"A")), r.meta.clear()))
        proc.lookup = shared.get if prebound else None  # type: ignore[attr-defined]
        return _make_req(meta=shared if prebound else {}), b"B", proc

    builders: dict[str, Any] = {
        "counting_metaclass_hash_box": lambda: (setattr(_CountingHashMeta, "hashes", 0), _make_req(box=_MetaCountedBox()))[1:] + (b"0", _proc_cls(lambda _s, r: setattr(r, "data", str(_CountingHashMeta.hashes).encode("ascii")))),
        "unhashable_metaclass_bytes_body": lambda: (_make_req(_UnhashableMetaBody(b"ok")), b"ok", _proc_cls(lambda _s, _r: None)),
        "colliding_non_str_vars_key": _colliding_vars_req,
        "spoofed_bytes_eq_metaclass_nonlocal_counter": lambda: (_reset_spoofed_counter(), b"1", _proc_cls(lambda _s, r: setattr(r, "data", r.box.next()))),
        "spoofed_bytes_eq_metaclass_method_annotations_alias": lambda: (setattr(_SpoofedAnnotatedBox.f, "__annotations__", {"value": b"A"}), _make_req(b"A", box=_SpoofedAnnotatedBox(), meta=_SpoofedAnnotatedBox.f.__annotations__))[1:] + (b"B", _proc_cls(lambda _s, r: (r.box.f.__annotations__.__setitem__("value", b"B"), setattr(r, "data", r.meta["value"])))),
        "tombstoned_mutable_set_pop_order": _tombstoned_set_case,
        "request_class_annotations_dict_alias": lambda: (urllib.request.Request.__annotations__.clear(), _make_req(meta=urllib.request.Request.__annotations__))[1:] + (b"B", _proc_cls(lambda _s, r: (r.meta.__setitem__("k", b"B"), setattr(r, "data", urllib.request.Request.__annotations__.get("k", b"A")), r.meta.clear()))),
        "nested_handler_dict_mutation_and_clear": lambda: _nested_dict_case(mutate=True),
        "nested_handler_dict_identity_check": lambda: _nested_dict_case(mutate=False),
        "slotted_handler_shared_dict": lambda: (s := {}, (_make_req(meta=s), b"B", _SlottedStateProcessor(s)))[1],
        "closure_handler_shared_dict": lambda: (s := {}, (_make_req(meta=s), b"B", _proc_cls(lambda _s, r: (s.__setitem__("k", b"B"), setattr(r, "data", r.meta.get("k", b"A")), s.clear()))))[1],
        "stash_on_first_attempt_handler_dict": _stashed_dict_case,
        "prebound_builtin_dict_get_lookup": lambda: _bound_get_case(prebound=True),
        "attempt1_stashed_builtin_dict_get_lookup": lambda: _bound_get_case(prebound=False),
        "contextvar_prebound_headers_get_lookup": lambda: _build_indirect_headers_get_case(cvar, via_cvar=True, prebound=True),
        "contextvar_attempt1_headers_get_lookup": lambda: _build_indirect_headers_get_case(cvar, via_cvar=True, prebound=False),
        "module_attr_prebound_headers_get_lookup": lambda: _build_indirect_headers_get_case(cvar, via_cvar=False, prebound=True),
        "module_attr_attempt1_headers_get_lookup": lambda: _build_indirect_headers_get_case(cvar, via_cvar=False, prebound=False),
        "contextvar_prebound_mutable_tuple_alias": lambda: _build_indirect_mutable_tuple_case(cvar, prebound=True),
        "contextvar_attempt1_mutable_tuple_alias": lambda: _build_indirect_mutable_tuple_case(cvar, prebound=False),
        "cvar_attempt1_tuple_wrap_headers": lambda: _build_attempt1_wrapped_headers_case(cvar, via_cvar=True, wrap_kind="tuple"),
        "cvar_attempt1_list_wrap_headers": lambda: _build_attempt1_wrapped_headers_case(cvar, via_cvar=True, wrap_kind="list"),
        "cvar_attempt1_dict_wrap_headers": lambda: _build_attempt1_wrapped_headers_case(cvar, via_cvar=True, wrap_kind="dict"),
        "mod_attempt1_tuple_wrap_headers": lambda: _build_attempt1_wrapped_headers_case(cvar, via_cvar=False, wrap_kind="tuple"),
        "mod_attempt1_list_wrap_headers": lambda: _build_attempt1_wrapped_headers_case(cvar, via_cvar=False, wrap_kind="list"),
        "mod_attempt1_dict_wrap_headers": lambda: _build_attempt1_wrapped_headers_case(cvar, via_cvar=False, wrap_kind="dict"),
    }
    attempt1_only_cases = ("stash_on_first_attempt_handler_dict", "attempt1_stashed_builtin_dict_get_lookup", "contextvar_attempt1_headers_get_lookup", "module_attr_attempt1_headers_get_lookup", "contextvar_attempt1_mutable_tuple_alias", "cvar_attempt1_tuple_wrap_headers", "cvar_attempt1_list_wrap_headers", "cvar_attempt1_dict_wrap_headers", "mod_attempt1_tuple_wrap_headers", "mod_attempt1_list_wrap_headers", "mod_attempt1_dict_wrap_headers")

    def _install_case() -> tuple[urllib.request.Request, bytes]:
        req_obj, exp, proc = builders[case_kind]()
        monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), proc, urllib.request.HTTPSHandler()))
        return req_obj, exp

    try:
        if case_kind == "prebound_builtin_dict_get_lookup":
            monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler()))
            stock_probe = urllib.request.Request("https://relay.example.test/v1/push", data=b"init", method="POST")
            stock_opener = urllib_security._secure_opener_from_installed_policy(stock_probe.full_url)
            assert urllib_security._resolve_retry_preconnect_context(stock_opener, stock_probe, 15.0) is not None
            assert urllib_security._resolve_retry_preconnect_context(stock_opener, _make_req(meta={}), 15.0) is None
            redir = SafeCredentialRedirectHandler("https://relay.example.test/v1/push")
            redir.shared = {}  # type: ignore[attr-defined]
            tainted_opener = urllib_security._secure_opener_from_installed_policy(stock_probe.full_url, redirect_handler=redir)
            assert urllib_security._resolve_retry_preconnect_context(tainted_opener, stock_probe, 15.0) is None
        probe_req, _ = _install_case()
        if case_kind not in attempt1_only_cases:
            probe_opener = urllib_security._secure_opener_from_installed_policy("https://relay.example.test/v1/push")
            assert urllib_security._resolve_retry_preconnect_context(probe_opener, probe_req, 15.0) is None
        assert case_kind != "counting_metaclass_hash_box" or _CountingHashMeta.hashes == 0
        ok_wire: list[bytes] = []
        monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: setattr(self, "sock", _FakeRawHttpSocket(_RAW_202_ACCEPTED, ok_wire)))
        ok_req, expected_body = _install_case()
        with opener_fn(ok_req, timeout=15.0) as ok_resp:
            assert ok_resp.status == 202 and b"".join(ok_wire).split(b"\r\n\r\n", 1)[1] == expected_body
        retry_wire: list[bytes] = []
        monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: (connect_calls.__setitem__("n", connect_calls["n"] + 1), (_ for _ in ()).throw(dns_exc) if connect_calls["n"] == 1 else setattr(self, "sock", _FakeRawHttpSocket(_RAW_202_ACCEPTED, retry_wire))))
        fail_req, _ = _install_case()
        with pytest.raises(urllib.error.URLError) as exc_info:
            opener_fn(fail_req, timeout=15.0)
        assert exc_info.value.reason is dns_exc and connect_calls["n"] == 1 and slept == [] and retry_wire == []
        assert case_kind != "counting_metaclass_hash_box" or _CountingHashMeta.hashes == 0
    finally:
        cvar.set(None)


@pytest.mark.parametrize("case_kind", ["proxy_callable_class_forbids_qualname", "processor_returns_stateful_get_method_subrequest", "processor_raising_dunder_class_after_request"])
@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
def test_proxy_callback_metaclasses_and_processor_subrequests_stay_passive(monkeypatch: pytest.MonkeyPatch, case_kind: str, opener_fn) -> None:
    """Codex v39..v43 A1-B5..A1-B7: ProxyHandler callable-class callbacks, processor-returned Request subclasses, and post-request __class__ guards must stay passive."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    if case_kind == "processor_raising_dunder_class_after_request":
        class _SealedClassProcessor(urllib.request.BaseHandler):
            handler_order, sealed = 100, False

            @property  # type: ignore[override]
            def __class__(self):
                if self.sealed:
                    raise RuntimeError("must not read __class__")
                return _SealedClassProcessor

            def https_request(self, req):
                self.sealed = True
                return req

        _SealedReason = type("_SealedReason", (TimeoutError,), {"__class__": property(lambda _self: (_ for _ in ()).throw(RuntimeError("must not read reason __class__")))})
        monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: setattr(self, "sock", _FakeRawHttpSocket(_RAW_202_ACCEPTED)))
        monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _SealedClassProcessor(), urllib.request.HTTPSHandler()))
        with opener_fn(urllib.request.Request("https://relay.example.test/v1/push", data=b"abc", method="POST"), timeout=15.0) as ok_resp:
            assert ok_resp.status == 202
        for err_obj in (TimeoutError("timed out"), _make_tagged_dns_timeout("relay.example.test"), _SealedReason("timed out")):
            slept.clear()
            monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({}), _SealedClassProcessor(), urllib.request.HTTPSHandler()))
            monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda _self, e=err_obj: (_ for _ in ()).throw(e))
            with pytest.raises(urllib.error.URLError) as exc_info:
                opener_fn(urllib.request.Request("https://relay.example.test/v1/push", data=b"abc", method="POST"), timeout=15.0)
            assert exc_info.value.reason is err_obj
        return
    if case_kind == "proxy_callable_class_forbids_qualname":
        def _ok202(_cls, req):
            resp = urllib.response.addinfourl(io.BytesIO(b'{"accepted":true}'), email.message.Message(), req.full_url, code=202)
            resp.msg = "Accepted"
            return resp

        _ForbidQualnameMeta = type("_ForbidQualnameMeta", (type,), {"__getattribute__": lambda cls, name: (_ for _ in ()).throw(RuntimeError("must not read __qualname__")) if name == "__qualname__" else type.__getattribute__(cls, name)})
        _CallableOpenCallback = _ForbidQualnameMeta("_CallableOpenCallback", (), {"__new__": _ok202})
        proxy = urllib.request.ProxyHandler({})
        proxy.https_open = _CallableOpenCallback  # type: ignore[attr-defined]
        monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(proxy))
        with opener_fn(urllib.request.Request("https://relay.example.test/v1/push", data=b"abc", method="POST"), timeout=15.0) as resp:
            assert resp.status == 202 and resp.read() == b'{"accepted":true}'
        return

    created_subs: list[Any] = []

    class _StatefulMethodSubReq(urllib.request.Request):
        calls = 0

        def get_method(self) -> str:
            self.calls += 1
            return "POST" if self.calls <= 2 else "GET"

    class _SubReqReplacingProcessor(urllib.request.BaseHandler):
        def https_request(self, req):
            sub = object.__new__(_StatefulMethodSubReq)
            vars(sub).update(vars(req))
            sub.calls = 0
            created_subs.append(sub)
            return sub

    wire_sent: list[bytes] = []
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: setattr(self, "sock", _FakeRawHttpSocket(_RAW_202_ACCEPTED, wire_sent)))
    raw_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(), _SubReqReplacingProcessor())
    with raw_opener.open(urllib.request.Request("https://relay.example.test/v1/push", data=b"abc", method="POST"), timeout=15.0) as base_resp:
        assert base_resp.status == 202
    baseline_calls, baseline_wire = created_subs.pop().calls, b"".join(wire_sent)
    assert baseline_calls == 2 and baseline_wire.startswith(b"POST /v1/push HTTP/1.1\r\n")
    wire_sent.clear()
    monkeypatch.setattr(urllib.request, "_opener", raw_opener)
    with opener_fn(urllib.request.Request("https://relay.example.test/v1/push", data=b"abc", method="POST"), timeout=15.0) as ok_resp:
        assert ok_resp.status == 202
    assert len(created_subs) == 1 and created_subs[0].calls == baseline_calls and b"".join(wire_sent) == baseline_wire
    connect_calls = {"n": 0}
    dns_exc = _make_tagged_dns_timeout("relay.example.test")
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", lambda self: (connect_calls.__setitem__("n", connect_calls["n"] + 1), (_ for _ in ()).throw(dns_exc)))
    with pytest.raises(urllib.error.URLError) as exc_info:
        opener_fn(urllib.request.Request("https://relay.example.test/v1/push", data=b"abc", method="POST"), timeout=15.0)
    assert exc_info.value.reason is dns_exc and connect_calls["n"] == 1 and slept == []


def test_open_credentialed_bytes_retries_preconnect_dns_strips_cross_origin_and_rejects_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cluster 4: open_credentialed_bytes() retries once on pre-connect DNS timeout with fresh stock Request,
    strips cross-origin credentials on redirect, and rejects streaming/non-bytes payloads with TypeError."""
    assert "open_credentialed_bytes" in urllib_security.__all__
    open_credentialed_bytes = urllib_security.open_credentialed_bytes

    for bad_body in (io.BytesIO(b"stream"), (chunk for chunk in (b"a", b"b")), "not-bytes", 123):
        with pytest.raises(TypeError):
            open_credentialed_bytes("https://relay.example.test/v1/push", data=bad_body, timeout=5.0)  # type: ignore[arg-type]

    with pytest.raises(TypeError):
        open_credentialed_bytes(12345, timeout=5.0)  # type: ignore[arg-type]

    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    connect_calls = {"n": 0}
    wire_sent: list[bytes] = []

    def _flaky_https_connect(self) -> None:
        connect_calls["n"] += 1
        if connect_calls["n"] == 1:
            raise _make_tagged_dns_timeout("relay.example.test")
        self.sock = _FakeRawHttpSocket(
            b'HTTP/1.1 200 OK\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}',
            wire_sent,
        )

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", _flaky_https_connect)
    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler()),
    )
    mutable_buf = bytearray(b'{"hello":"world"}')
    try:
        with open_credentialed_bytes(
            "https://relay.example.test/v1/push",
            data=memoryview(mutable_buf),
            headers=[("Authorization", "Bearer relay-token"), ("Content-Type", "application/json")],
            method="POST",
            timeout=15.0,
        ) as resp:
            assert resp.read() == b'{"ok":true}'
    finally:
        hb.invalidate_dns_cache()

    assert connect_calls["n"] == 2 and slept == [0.25]
    raw_wire = b"".join(wire_sent)
    assert raw_wire.count(b'{"hello":"world"}') == 1
    assert b"Authorization: Bearer relay-token" in raw_wire

    # Cross-origin redirect must strip arbitrary credentials just like open_credentialed_url.
    source = _server()
    sink = _server()
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://localhost:{sink.server_port}/sink"
    monkeypatch.setattr(urllib.request, "_opener", None)
    try:
        with open_credentialed_bytes(
            f"http://127.0.0.1:{source.server_port}/redirect",
            headers=_credential_headers(),
            timeout=3.0,
        ) as response:
            response.read()
    finally:
        source.shutdown()
        sink.shutdown()

    method, redirected_headers = _RecordingHandler.requests[-1]
    assert method == "GET"
    assert redirected_headers["accept"] == "application/json"
    assert redirected_headers["user-agent"] == "hermes-test"
    for secret_name in ("authorization", "cookie", "cf-access-client-secret", "x-custom-auth"):
        assert secret_name not in redirected_headers


def test_urllib_security_structural_no_gc_and_under_750_lines() -> None:
    """Cluster 4 Structural Guard: hermes_cli/urllib_security.py MUST NOT import gc and MUST remain < 750 lines."""
    import ast
    from pathlib import Path

    target = Path(urllib_security.__file__).resolve()
    source = target.read_text(encoding="utf-8")
    lines = source.splitlines()
    assert len(lines) < 750, f"Expected urllib_security.py < 750 lines, got {len(lines)}"

    tree = ast.parse(source, filename=str(target))
    gc_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "gc" or alias.name.startswith("gc."):
                    gc_imports.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "gc" or (node.module and node.module.startswith("gc.")):
                gc_imports.append(f"line {node.lineno}: from {node.module} import ...")
    assert gc_imports == [], f"Forbidden gc import(s) in urllib_security.py: {gc_imports}"
