"""Wire-level tests for credential-safe stdlib urllib redirects."""

from __future__ import annotations

import asyncio
import concurrent.futures
from dataclasses import dataclass
import email.message
import gc
import http.client
import importlib
import io
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import queue
import socket
import ssl
from threading import Event, Thread
from typing import Any
import urllib.error
import urllib.request
import urllib.response
import weakref

import pytest

from hermes_cli import urllib_security
from hermes_cli.urllib_security import (
    NoRedirectHandler,
    SafeCredentialRedirectHandler,
    dials_loopback,
    open_credentialed_url,
    open_tls_or_loopback_url,
    url_origin,
)


class _Response:
    def __init__(self, payload: bytes = b"{}") -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self) -> bytes:
        return self._payload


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
    request = urllib.request.Request(
        "https://a.example.test/models", headers=_credential_headers()
    )
    handler = SafeCredentialRedirectHandler(request.full_url)

    same_origin = handler.redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "https://a.example.test/step-two",
    )
    assert same_origin is not None
    same_headers = {name.lower(): value for name, value in same_origin.header_items()}
    assert "authorization" in same_headers

    cross_origin = handler.redirect_request(
        same_origin,
        None,
        302,
        "Found",
        {},
        "https://b.example.test/step-three",
    )
    assert cross_origin is not None
    cross_headers = {name.lower(): value for name, value in cross_origin.header_items()}
    assert "authorization" not in cross_headers
    assert "cf-access-client-secret" not in cross_headers

    returned = handler.redirect_request(
        cross_origin,
        None,
        302,
        "Found",
        {},
        "https://a.example.test/final",
    )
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
    for name in (
        "HERMES_CA_BUNDLE",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    ):
        monkeypatch.delenv(name, raising=False)


def test_hermes_owned_opener_uses_resolved_https_context(monkeypatch):
    from hermes_cli import urllib_security

    context = ssl.create_default_context()
    monkeypatch.setattr(urllib.request, "_opener", None)
    monkeypatch.setattr(urllib_security, "_resolved_https_context", lambda: context)

    opener = urllib_security._secure_opener_from_installed_policy(
        "https://models.example.test/catalog"
    )

    https_handlers = [
        handler
        for handler in opener.handlers
        if isinstance(handler, urllib.request.HTTPSHandler)
    ]
    assert len(https_handlers) == 1
    assert getattr(https_handlers[0], "_context", None) is context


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
    """Resolving trust for a Hermes opener must put truststore in force.

    A stdlib urllib request is the call path certifi never covered (the
    llama.cpp engine download among them), so the install has to happen here
    and not only on the httpx side.
    """
    import ssl

    from hermes_cli import urllib_security

    urllib_security._resolved_https_context()

    assert ssl.SSLContext.__module__.startswith("truststore")


def test_installed_https_context_is_preserved(monkeypatch):
    from hermes_cli import urllib_security

    context = ssl.create_default_context()
    installed = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context)
    )
    monkeypatch.setattr(urllib.request, "_opener", installed)

    def unexpected_context_resolution():
        raise AssertionError("installed TLS policy must remain authoritative")

    monkeypatch.setattr(
        urllib_security,
        "_resolved_https_context",
        unexpected_context_resolution,
    )

    opener = urllib_security._secure_opener_from_installed_policy(
        "https://models.example.test/catalog"
    )

    https_handlers = [
        handler
        for handler in opener.handlers
        if isinstance(handler, urllib.request.HTTPSHandler)
    ]
    assert len(https_handlers) == 1
    assert getattr(https_handlers[0], "_context", None) is context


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
    ("http://localhost:9/relay", True),
    ("http://LOCALHOST:9/relay", True),
    ("http://localhost.:9/relay", True),
    ("http://127.0.0.1:9/relay", True),
    ("http://[::1]:9/relay", True),
    ("http://localhost..:9/relay", False),
    ("http://127.0.0.1.:9/relay", False),
    ("http://relay.example.test/relay", False),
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


def test_off_loop_post_bytes_retries_once_on_preconnect_dns_timeout_clears_host_cache_and_redacts_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Task 3.1(a): Off-loop non-redirected POST with bytes retries once after 0.25s backoff, clears only target host negative DNS timeout cache, passes remaining budget, and redacts [URLLIB_DNS_RETRY]."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    dns_now = [500.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: dns_now[0], raising=False)

    # Seed negative TimeoutError entries for target host and an unrelated host in hermes_bootstrap.
    with hb._DNS_CACHE_LOCK:
        hb._dns_cache_put_locked(
            (("Relay.Example.", 443), 0, socket.SOCK_STREAM),
            dns_now[0] + 3.0,
            False,
            (TimeoutError, ("DNS resolution timed out for Relay.Example.",)),
        )
        hb._dns_cache_put_locked(
            (("other.example", 443), 0, socket.SOCK_STREAM),
            dns_now[0] + 3.0,
            False,
            (TimeoutError, ("DNS resolution timed out for other.example",)),
        )

    clock = [100.0]
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_clock", lambda: clock[0], raising=False)

    def _fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(urllib_security, "_urllib_sleep", _fake_sleep, raising=False)

    attempts: list[tuple[str, bytes | None, Any]] = []

    def _http_response(url: str, code: int = 200, body: bytes = b"", headers: dict[str, str] | None = None):
        hdrs = email.message.Message()
        for k, v in (headers or {}).items():
            hdrs[k] = v
        resp = urllib.response.addinfourl(io.BytesIO(body), hdrs, url, code=code)
        resp.msg = "OK" if code == 200 else "Redirect"
        return resp

    class _FlakyDnsTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            attempts.append((req.get_method(), req.data, req.timeout))
            if len(attempts) == 1:
                clock[0] += 3.0
                raise urllib.error.URLError(_make_tagged_dns_timeout("relay.example", "Relay.Example."))
            return _http_response(req.full_url, 200, b'{"delivered":true}')

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _FlakyDnsTransport()),
    )

    request = urllib.request.Request(
        "https://Relay.Example.:443/v1/push?token=super-secret-query&device=xyz",
        data=b'{"title":"ping"}',
        headers={"Authorization": "Bearer super-secret-bearer", "Content-Type": "application/json"},
        method="POST",
    )
    caplog.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_cli.urllib_security"):
            with open_credentialed_url(request, timeout=15.0) as resp:
                assert resp.read() == b'{"delivered":true}'

        assert slept == [0.25]
        assert len(attempts) == 2
        assert attempts[0] == ("POST", b'{"title":"ping"}', 15.0)
        assert attempts[1][0] == "POST"
        assert attempts[1][1] == b'{"title":"ping"}'
        assert attempts[1][2] == pytest.approx(11.75)

        with hb._DNS_CACHE_LOCK:
            assert (("Relay.Example.", 443), 0, socket.SOCK_STREAM) not in hb._DNS_CACHE
            assert (("other.example", 443), 0, socket.SOCK_STREAM) in hb._DNS_CACHE

        retry_logs = [r.getMessage() for r in caplog.records if "[URLLIB_DNS_RETRY]" in r.getMessage()]
        assert len(retry_logs) == 1
        assert "host=relay.example" in retry_logs[0]
        assert "remaining_s=11.75" in retry_logs[0]
        for secret_fragment in ("super-secret-query", "super-secret-bearer", "/v1/push", "token="):
            assert secret_fragment not in retry_logs[0]

        # Verify max 1 retry cap + socket._GLOBAL_DEFAULT_TIMEOUT sentinel handling on open_tls_or_loopback_url.
        slept.clear()
        sentinel_calls = []

        class _AlwaysDnsTimeoutTransport(urllib.request.BaseHandler):
            handler_order = 490

            def https_open(self, req):
                sentinel_calls.append(req.timeout)
                raise urllib.error.URLError(TimeoutError("DNS resolution timed out for relay.example"))

        monkeypatch.setattr(
            urllib.request,
            "_opener",
            urllib.request.build_opener(urllib.request.ProxyHandler({}), _AlwaysDnsTimeoutTransport()),
        )
        req_sentinel = urllib.request.Request("https://relay.example/v1/register", method="GET")
        with pytest.raises(urllib.error.URLError):
            open_tls_or_loopback_url(req_sentinel, timeout=socket._GLOBAL_DEFAULT_TIMEOUT)  # type: ignore[arg-type]
        assert len(sentinel_calls) == 2
        assert slept == [0.25]
    finally:
        hb.invalidate_dns_cache()


def test_running_event_loop_performs_zero_dns_timeout_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 3.1(b): Zero retry and zero backoff sleep when called on a running asyncio event loop."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    calls = {"n": 0}

    class _DnsTimeoutTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            calls["n"] += 1
            raise urllib.error.URLError(_make_tagged_dns_timeout("relay.example"))

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _DnsTimeoutTransport()),
    )

    async def _invoke_on_loop() -> None:
        req = urllib.request.Request("https://relay.example/v1/push", data=b"{}", method="POST")
        with pytest.raises(urllib.error.URLError):
            open_credentialed_url(req, timeout=15.0)

    asyncio.run(_invoke_on_loop())
    assert calls["n"] == 1
    assert slept == []


@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
@pytest.mark.parametrize(
    ("redirect_code", "redirect_target", "timeout_host"),
    [
        (302, "https://hop2.example.test/sink", "hop2.example.test"),
        (302, "https://relay.example.test/step2", "relay.example.test"),
        (307, "https://relay.example.test/step2", "relay.example.test"),
    ],
)
def test_redirect_hop_dns_timeout_performs_zero_retries(
    monkeypatch: pytest.MonkeyPatch,
    opener_fn,
    redirect_code: int,
    redirect_target: str,
    timeout_host: str,
) -> None:
    """Task 3.1(c) + A1-V2-NB-1: Zero retry when Attempt 1 saw a 302/307 redirect (cross-host or same-host) before hitting a DNS TimeoutError."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    calls: list[str] = []

    class _RedirectThenDnsTimeoutTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            calls.append(req.full_url)
            if len(calls) == 1:
                hdrs = email.message.Message()
                hdrs["Location"] = redirect_target
                resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, req.full_url, code=redirect_code)
                resp.msg = "Redirect"
                return resp
            raise urllib.error.URLError(_make_tagged_dns_timeout(timeout_host))

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _RedirectThenDnsTimeoutTransport()),
    )
    req = urllib.request.Request("https://relay.example.test/step1", method="GET")
    with pytest.raises(urllib.error.URLError):
        opener_fn(req, timeout=15.0)

    # Hop 1 redirected (302/307) + hop 2 failed DNS timeout -> _redirect_seen blocks retry (2 hops, 0 retries).
    assert slept == []
    assert len(calls) == 2

    # A1-V2-NB-1: _TlsOrLoopbackRedirectHandler sets _redirect_seen=True even when refusing a redirect before super().
    tls_handler = urllib_security._TlsOrLoopbackRedirectHandler("https://relay.example.test/step1")
    assert tls_handler._redirect_seen is False
    with pytest.raises(urllib.error.URLError, match="redirect refused"):
        tls_handler.redirect_request(
            req, io.BytesIO(b""), 302, "Found", {}, "http://evil.example.test/cleartext"
        )
    assert tls_handler._redirect_seen is True


def test_mismatched_timed_out_host_performs_zero_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 3.1(c): Zero retry when _hermes_dns_host does not match url_origin(request.full_url)[1]."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    calls = {"n": 0}

    class _MismatchedHostDnsTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            calls["n"] += 1
            raise urllib.error.URLError(_make_tagged_dns_timeout("proxy.other.test", "relay.example.test"))

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _MismatchedHostDnsTransport()),
    )
    req = urllib.request.Request("https://relay.example.test/v1/push", data=b"{}", method="POST")
    with pytest.raises(urllib.error.URLError):
        open_credentialed_url(req, timeout=15.0)
    assert calls["n"] == 1
    assert slept == []


@pytest.mark.parametrize("failure_kind", ["http_503", "gaierror", "tcp_timeout", "redirect_refusal"])
def test_non_dns_timeout_errors_perform_zero_retries(
    monkeypatch: pytest.MonkeyPatch, failure_kind: str
) -> None:
    """Task 3.1(d): Zero retry on HTTPError, socket.gaierror, TCP TimeoutError('timed out'), and redirect refusal URLError."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    calls = {"n": 0}

    class _FailingTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            calls["n"] += 1
            if failure_kind == "http_503":
                raise urllib.error.HTTPError(
                    req.full_url, 503, "Service Unavailable", email.message.Message(), io.BytesIO(b"")
                )
            if failure_kind == "gaierror":
                raise urllib.error.URLError(socket.gaierror(socket.EAI_NONAME, "nxdomain"))
            if failure_kind == "tcp_timeout":
                raise urllib.error.URLError(TimeoutError("timed out"))
            hdrs = email.message.Message()
            hdrs["Location"] = "http://evil.example.test/cleartext"
            resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, req.full_url, code=302)
            resp.msg = "Found"
            return resp

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _FailingTransport()),
    )
    req = urllib.request.Request("https://relay.example.test/v1/push")
    expected_exc = urllib.error.HTTPError if failure_kind == "http_503" else urllib.error.URLError
    with pytest.raises(expected_exc):
        open_tls_or_loopback_url(req, timeout=15.0)
    assert calls["n"] == 1
    assert slept == []


def test_tight_timeout_budget_and_streaming_body_perform_zero_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 3.1(e): Zero retry when remaining numeric timeout budget < 1.25s or request.data is a non-bytes streaming object."""
    clock = [200.0]
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_clock", lambda: clock[0], raising=False)
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)

    calls = {"n": 0, "elapsed": 0.0}

    class _DnsTimeoutTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            calls["n"] += 1
            clock[0] += calls["elapsed"]
            raise urllib.error.URLError(_make_tagged_dns_timeout("relay.example.test"))

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _DnsTimeoutTransport()),
    )

    # 1. Remaining budget after Attempt 1 is 4.0 - 2.80 = 1.20s (< 1.25s required).
    calls["n"] = 0
    calls["elapsed"] = 2.80
    req1 = urllib.request.Request("https://relay.example.test/v1/push", data=b"{}", method="POST")
    with pytest.raises(urllib.error.URLError):
        open_credentialed_url(req1, timeout=4.0)
    assert calls["n"] == 1
    assert slept == []

    # 2. Upfront budget 1.0s < 1.25s.
    calls["n"] = 0
    calls["elapsed"] = 0.0
    req2 = urllib.request.Request("https://relay.example.test/v1/push", data=b"{}", method="POST")
    with pytest.raises(urllib.error.URLError):
        open_credentialed_url(req2, timeout=1.0)
    assert calls["n"] == 1
    assert slept == []

    # 3. Non-bytes streaming body (io.BytesIO) with ample timeout=15.0 -> fail closed (0 retries).
    calls["n"] = 0
    calls["elapsed"] = 1.0
    req3 = urllib.request.Request(
        "https://relay.example.test/v1/push",
        data=io.BytesIO(b"stream-payload"),
        headers={"Content-Length": "14"},
        method="POST",
    )
    with pytest.raises(urllib.error.URLError):
        open_credentialed_url(req3, timeout=15.0)
    assert calls["n"] == 1
    assert slept == []


def test_cross_origin_credential_stripping_preserved_across_dns_timeout_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 3.1(f): When Attempt 1 hits pre-connect DNS TimeoutError and Attempt 2 receives a cross-origin 302 redirect, all secrets remain stripped on the redirected hop."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)

    source = _server()
    sink = _server()
    _RecordingHandler.requests = []
    _RecordingHandler.redirect_status = 302
    _RecordingHandler.redirect_to = f"http://localhost:{sink.server_port}/sink"

    real_http_handler = urllib.request.HTTPHandler()
    attempts = {"n": 0}

    class _FirstAttemptDnsTimeoutHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise urllib.error.URLError(_make_tagged_dns_timeout("127.0.0.1"))
            return real_http_handler.http_open(req)

    installed = urllib.request.build_opener(_FirstAttemptDnsTimeoutHTTPHandler())
    installed.addheaders = [("X-Opener-Secret", "must-not-cross-on-retry")]
    monkeypatch.setattr(urllib.request, "_opener", installed)
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{source.server_port}/redirect",
            headers=_credential_headers(),
        )
        with open_credentialed_url(request, timeout=10.0) as response:
            response.read()
    finally:
        source.shutdown()
        sink.shutdown()

    assert slept == [0.25]
    assert attempts["n"] == 3  # Attempt 1 (DNS timeout) + Attempt 2 (source 302) + Redirect hop (sink 200)
    method, headers = _RecordingHandler.requests[-1]
    assert method == "GET"
    assert headers["accept"] == "application/json"
    assert headers["user-agent"] == "hermes-test"
    for secret_header in (
        "authorization",
        "cookie",
        "cf-access-client-secret",
        "x-custom-auth",
        "x-opener-secret",
    ):
        assert secret_header not in headers


@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
@pytest.mark.parametrize("followup_via_parent", [True, False])
def test_accepted_post_never_replays_when_response_processor_follow_up_hits_dns_timeout(
    monkeypatch: pytest.MonkeyPatch,
    opener_fn,
    followup_via_parent: bool,
) -> None:
    """Codex v4 A2-B1: Once transport returns an HTTP response (e.g. 202 Accepted on POST /push), a same-host DNS timeout inside a response processor MUST NOT replay the accepted POST."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    seen_requests: list[tuple[str, str]] = []

    class _PushTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            seen_requests.append((req.get_method(), req.full_url))
            if req.full_url.endswith("/push"):
                resp = urllib.response.addinfourl(
                    io.BytesIO(b'{"accepted":true}'), email.message.Message(), req.full_url, code=202
                )
                resp.msg = "Accepted"
                return resp
            raise urllib.error.URLError(_make_tagged_dns_timeout("relay.example.test"))

    class _FollowUpStatusProcessor(urllib.request.BaseHandler):
        # Run ahead of default response processors to prove ordering independence.
        handler_order = 100

        def https_response(self, req, response):
            if req.full_url.endswith("/push") and response.code == 202:
                if followup_via_parent:
                    status_req = urllib.request.Request("https://relay.example.test/status", method="GET")
                    return self.parent.open(status_req, timeout=req.timeout)
                raise urllib.error.URLError(_make_tagged_dns_timeout("relay.example.test"))
            return response

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _PushTransport(),
            _FollowUpStatusProcessor(),
        ),
    )

    post_req = urllib.request.Request(
        "https://relay.example.test/push",
        data=b'{"notification":"once-only"}',
        headers={"Authorization": "Bearer secret"},
        method="POST",
    )
    with pytest.raises(urllib.error.URLError):
        opener_fn(post_req, timeout=15.0)

    assert slept == []
    push_posts = [m for m, u in seen_requests if u.endswith("/push")]
    assert push_posts == ["POST"]


@pytest.mark.parametrize("opener_fn", [open_credentialed_url, open_tls_or_loopback_url])
def test_accepted_post_never_replays_when_transport_uses_separate_urlopen(
    monkeypatch: pytest.MonkeyPatch,
    opener_fn,
) -> None:
    """Codex v6 A2-B1: Installed transport that handles POST 202 Accepted and calls separate urllib.request.urlopen() before returning MUST NOT replay the accepted POST."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)
    seen_requests: list[tuple[str, str]] = []

    class _NestedUrlopenTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            seen_requests.append((req.get_method(), req.full_url))
            if req.full_url.endswith("/push"):
                # Simulate accepted POST followed by separate urllib.request.urlopen() status check.
                status_req = urllib.request.Request("https://relay.example.test/status", method="GET")
                urllib.request.urlopen(status_req, timeout=req.timeout)
                resp = urllib.response.addinfourl(
                    io.BytesIO(b'{"accepted":true}'), email.message.Message(), req.full_url, code=202
                )
                resp.msg = "Accepted"
                return resp
            raise urllib.error.URLError(_make_tagged_dns_timeout("relay.example.test"))

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _NestedUrlopenTransport()),
    )

    post_req = urllib.request.Request(
        "https://relay.example.test/push",
        data=b'{"notification":"once-only"}',
        headers={"Authorization": "Bearer secret"},
        method="POST",
    )
    with pytest.raises(urllib.error.URLError):
        opener_fn(post_req, timeout=15.0)

    assert slept == []
    assert [m for m, u in seen_requests if u.endswith("/push")] == ["POST"]


def test_http_connection_send_provenance_blocks_post_send_replay_while_allowing_real_wire_preconnect_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v6 A2-B1 + A1-H4 + A1-H6: Transmitting bytes over HTTPConnection.send blocks replay, registered foreign handler attributes never crash retry, and real stdlib HTTPHandler pre-connect DNS timeout retries cleanly."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)

    server = _server()
    _RecordingHandler.requests = []
    try:
        # Part 1 (Variant A): Custom BaseHandler transmits POST directly via http.client.HTTPConnection,
        # then hits a real Hermes pre-connect DNS timeout on a follow-up status check -> 0 parent retries.
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, family=0, type=0, proto=0, flags=0: (
                (_ for _ in ()).throw(_make_tagged_dns_timeout("localhost"))
                if host == "localhost"
                else [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]
            ),
        )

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

        monkeypatch.setattr(
            urllib.request,
            "_opener",
            urllib.request.build_opener(_DirectHttpConnectionTransport()),
        )
        for opener_fn in (open_credentialed_url, open_tls_or_loopback_url):
            _RecordingHandler.requests = []
            slept.clear()
            req_sent = urllib.request.Request(
                f"http://localhost:{server.server_port}/sink",
                data=b"{}",
                method="POST",
            )
            with pytest.raises((urllib.error.URLError, TimeoutError)):
                opener_fn(req_sent, timeout=10.0)
            assert slept == []
            assert len(_RecordingHandler.requests) == 1

        # Part 2 (A1-H4 + A1-H6 + Real HTTPHandler pre-connect DNS timeout E2E):
        # Foreign handler implements recognized http_request/https_request callbacks so OpenerDirector registers it,
        # while carrying conflicting _requests_started=[] and incompatible reset_for_retry(req) signature.
        foreign_callbacks: list[str] = []

        class _ForeignAttrHandler(urllib.request.BaseHandler):
            _requests_started = ["foreign-list"]
            _redirect_seen = "foreign-truthy"
            _response_received = "foreign-truthy"

            def http_request(self, req):
                foreign_callbacks.append(req.full_url)
                return req

            https_request = http_request

            def reset_for_retry(self, required_arg):
                raise AssertionError(f"must not call foreign reset_for_retry({required_arg})")

        hb.invalidate_dns_cache()
        _RecordingHandler.requests = []
        dns_calls = {"n": 0}

        def _first_dns_timeout_then_loopback(host, port, family=0, type=0, proto=0, flags=0):
            dns_calls["n"] += 1
            if dns_calls["n"] == 1:
                raise _make_tagged_dns_timeout("localhost")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]

        monkeypatch.setattr(socket, "getaddrinfo", _first_dns_timeout_then_loopback)
        monkeypatch.setattr(
            urllib.request,
            "_opener",
            urllib.request.build_opener(urllib.request.HTTPHandler(), _ForeignAttrHandler()),
        )
        req_real = urllib.request.Request(
            f"http://localhost:{server.server_port}/sink",
            data=b"{}",
            headers={"Authorization": "Bearer secret"},
            method="POST",
        )
        with open_tls_or_loopback_url(req_real, timeout=10.0) as resp:
            assert resp.status == 200
        assert slept == [0.25]
        assert dns_calls["n"] == 2
        assert len(foreign_callbacks) == 2
        assert len(_RecordingHandler.requests) == 1
    finally:
        server.shutdown()
        hb.invalidate_dns_cache()


@pytest.mark.parametrize("placement", ["both_in_worker", "split_parent_super_status"])
@pytest.mark.parametrize("dispatch_mode", ["inline", "threadpool", "raw_thread"])
@pytest.mark.parametrize("parent_opener", [open_credentialed_url, open_tls_or_loopback_url])
@pytest.mark.parametrize("child_opener", [open_credentialed_url, open_tls_or_loopback_url])
def test_nested_hermes_openers_never_replay_accepted_parent_post_while_preserving_child_retry(
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
    dispatch_mode: str,
    parent_opener,
    child_opener,
) -> None:
    """Codex v8/v10/v12 A2-B1 + A1-H9: Accepted POST delegated inline, via ThreadPoolExecutor, or via raw Thread (both when status runs in worker and when status runs via parent super().http_open) MUST NEVER replay (1 POST, 1 wire body, 0 parent retries)."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)

    wire_bodies: list[bytes] = []
    post_count = {"n": 0}
    status_attempts = {"n": 0}
    status_recovers_on_child_retry = {"enabled": False}

    class _FakeAcceptedSocket:
        def __init__(self) -> None:
            self._reply = io.BytesIO(
                b"HTTP/1.1 202 Accepted\r\nContent-Length: 17\r\nConnection: close\r\n\r\n"
                b'{"accepted":true}'
            )

        def sendall(self, data: bytes) -> None:
            wire_bodies.append(bytes(data))

        def makefile(self, mode: str = "rb", *_args, **_kwargs):
            return self._reply

        def close(self) -> None:
            pass

    class _InMemoryAcceptedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = _FakeAcceptedSocket()  # type: ignore[assignment]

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
        wire_bodies.clear()
        slept.clear()
        post_count["n"] = 0
        status_attempts["n"] = 0

        class _InnerLeafTransport(urllib.request.BaseHandler):
            handler_order = 490

            def http_open(self, req):
                if req.full_url.endswith("/push-inner"):
                    post_count["n"] += 1
                    conn = _InMemoryAcceptedHTTPConnection("localhost", 80, timeout=req.timeout)
                    try:
                        conn.request("POST", "/push-inner", body=req.data or b"")
                        raw = conn.getresponse()
                        body = raw.read()
                    finally:
                        conn.close()
                    resp = urllib.response.addinfourl(
                        io.BytesIO(body), email.message.Message(), req.full_url, code=202
                    )
                    resp.msg = "Accepted"
                    return resp
                status_attempts["n"] += 1
                if status_recovers_on_child_retry["enabled"] and status_attempts["n"] >= 2:
                    resp = urllib.response.addinfourl(
                        io.BytesIO(b'{"status":"ok"}'), email.message.Message(), req.full_url, code=200
                    )
                    resp.msg = "OK"
                    return resp
                raise urllib.error.URLError(_make_tagged_dns_timeout(url_origin(req.full_url)[1]))

            https_open = http_open

        if placement == "both_in_worker":
            class _OuterForwardingTransport(urllib.request.BaseHandler):
                handler_order = 490

                def _forward(self, req):
                    monkeypatch.setattr(
                        urllib.request,
                        "_opener",
                        urllib.request.build_opener(urllib.request.ProxyHandler({}), _InnerLeafTransport()),
                    )
                    inner_post = urllib.request.Request(
                        "https://relay.example.test/push-inner",
                        data=req.data,
                        headers={"Authorization": "Bearer secret"},
                        method="POST",
                    )
                    with child_opener(inner_post, timeout=req.timeout) as post_resp:
                        post_resp.read()
                    status_req = urllib.request.Request("https://relay.example.test/status", method="GET")
                    return child_opener(status_req, timeout=req.timeout)

                def https_open(self, req):
                    if not req.full_url.endswith("/push"):
                        return _InnerLeafTransport().https_open(req)
                    return _dispatch(self._forward, req)

            monkeypatch.setattr(
                urllib.request,
                "_opener",
                urllib.request.build_opener(urllib.request.ProxyHandler({}), _OuterForwardingTransport()),
            )
            parent_req = urllib.request.Request(
                "https://relay.example.test/push",
                data=b'{"notification":"nested-once"}',
                headers={"Authorization": "Bearer secret"},
                method="POST",
            )
            if not status_recovers_on_child_retry["enabled"]:
                with pytest.raises(urllib.error.URLError):
                    parent_opener(parent_req, timeout=15.0)
            else:
                with parent_opener(parent_req, timeout=15.0) as ok_resp:
                    assert ok_resp.read() == b'{"status":"ok"}'

            assert post_count["n"] == 1
            assert b"".join(wire_bodies).count(b'{"notification":"nested-once"}') == 1
            assert status_attempts["n"] == 2
            assert slept == [0.25]
            return

        # placement == "split_parent_super_status": worker performs accepted POST via child_opener,
        # then parent thread invokes super().http_open(self.http_request(status)) hitting real DNS timeout.
        def _timeout_localhost_dns(host, port, family=0, type=0, proto=0, flags=0):
            status_attempts["n"] += 1
            raise _make_tagged_dns_timeout("localhost")

        monkeypatch.setattr(socket, "getaddrinfo", _timeout_localhost_dns)

        class _SplitHTTPHandler(urllib.request.HTTPHandler):
            def _post_only(self, payload: bytes | None, req_timeout: Any) -> None:
                inner_opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}), _InnerLeafTransport()
                )
                monkeypatch.setattr(urllib.request, "_opener", inner_opener)
                inner_post = urllib.request.Request(
                    "http://localhost/push-inner",
                    data=payload,
                    headers={"Authorization": "Bearer secret"},
                    method="POST",
                )
                with child_opener(inner_post, timeout=req_timeout) as post_resp:
                    post_resp.read()

            def http_open(self, req):
                if req.full_url.endswith("/push"):
                    _dispatch(self._post_only, req.data, req.timeout)
                    status = urllib.request.Request("http://localhost/status", method="GET")
                    status.timeout = req.timeout  # type: ignore[attr-defined]
                    return super().http_open(self.http_request(status))  # type: ignore[attr-defined]
                return super().http_open(req)

        monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(_SplitHTTPHandler()))
        split_req = urllib.request.Request(
            "http://localhost/push",
            data=b'{"notification":"split-once"}',
            headers={"Authorization": "Bearer secret"},
            method="POST",
        )
        with pytest.raises(urllib.error.URLError):
            parent_opener(split_req, timeout=15.0)

        assert post_count["n"] == 1
        assert b"".join(wire_bodies).count(b'{"notification":"split-once"}') == 1
        assert status_attempts["n"] == 1
        assert slept == []

    try:
        status_recovers_on_child_retry["enabled"] = False
        _run_case()
        if placement == "both_in_worker":
            status_recovers_on_child_retry["enabled"] = True
            _run_case()
    finally:
        hb.invalidate_dns_cache()


def test_frozen_dataclass_exception_reason_preserves_urlerror_without_frozen_instance_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v12 A1-B1: URLError wrapping a @dataclass(frozen=True) Exception reason MUST NOT raise FrozenInstanceError on Hermes openers or native urlopen()."""
    @dataclass(frozen=True)
    class _FrozenReason(Exception):
        code: int = 42

    class _FrozenReasonHandler(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, _req):
            raise urllib.error.URLError(_FrozenReason(code=99))

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _FrozenReasonHandler()),
    )

    for fn in (
        lambda r: open_credentialed_url(r, timeout=5.0),
        lambda r: open_tls_or_loopback_url(r, timeout=5.0),
        lambda r: urllib.request.urlopen(r, timeout=5.0),
    ):
        req = urllib.request.Request("https://relay.example.test/frozen")
        with pytest.raises(urllib.error.URLError) as exc_info:
            fn(req)
        assert isinstance(exc_info.value.reason, _FrozenReason)
        assert exc_info.value.reason.code == 99


@pytest.mark.skipif(
    not hasattr(concurrent.futures, "InterpreterPoolExecutor"),
    reason="InterpreterPoolExecutor requires Python 3.14+",
)
def test_interpreter_pool_executor_inside_installed_handler_remains_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v12 A1-B2: Installed HTTP handler using Python 3.14 InterpreterPoolExecutor.submit(pow, 2, 3) succeeds without NotShareableError."""
    class _SubinterpreterHandler(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            executor_cls = concurrent.futures.InterpreterPoolExecutor  # type: ignore[attr-defined]
            with executor_cls(max_workers=1) as ex:
                computed = ex.submit(pow, 2, 3).result(timeout=15.0)
            resp = urllib.response.addinfourl(
                io.BytesIO(str(computed).encode("ascii")),
                email.message.Message(),
                req.full_url,
                code=200,
            )
            resp.msg = "OK"
            return resp

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _SubinterpreterHandler()),
    )
    for opener_fn in (open_credentialed_url, open_tls_or_loopback_url):
        req = urllib.request.Request("https://relay.example.test/compute")
        with opener_fn(req, timeout=15.0) as resp:
            assert resp.read() == b"8"


def test_urllib_hooks_preserve_event_loop_sync_dns_caller_attribution(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Codex v12 Hardening: Installing urllib provenance hooks must not mask distinct caller frames in [EVENT_LOOP_SYNC_DNS] warnings."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    urllib_security._ensure_attempt_provenance_hooks()

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, family=0, type=0, proto=0, flags=0: (_ for _ in ()).throw(
            socket.gaierror(socket.EAI_NONAME, "nxdomain")
        ),
    )

    async def _caller_alpha() -> None:
        conn = http.client.HTTPConnection("sync-loop-host.example", 80, timeout=1.0)
        with pytest.raises(socket.gaierror):
            conn.request("GET", "/a")

    async def _caller_beta() -> None:
        conn = http.client.HTTPConnection("sync-loop-host.example", 80, timeout=1.0)
        with pytest.raises(socket.gaierror):
            conn.request("GET", "/b")

    async def _run_both() -> None:
        await _caller_alpha()
        await _caller_beta()

    caplog.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_bootstrap"):
            asyncio.run(_run_both())
        warns = [r.getMessage() for r in caplog.records if "[EVENT_LOOP_SYNC_DNS]" in r.getMessage()]
        assert len(warns) == 2, f"Expected 2 distinct caller warnings, got {warns}"
        assert any("_caller_alpha" in w for w in warns)
        assert any("_caller_beta" in w for w in warns)
        assert all(
            hook_name not in w
            for w in warns
            for hook_name in ("_instance_send", "_tracked_do_open", "_tracked_opener_open", "_tracked_http_send")
        )
    finally:
        hb.invalidate_dns_cache()


def test_custom_http_handler_do_open_receives_real_http_connection_subclass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v14 A1-B3: Installed HTTPHandler overriding do_open() receives a real HTTPConnection class (issubclass + class attrs intact)."""
    server = _server()
    inspected_classes: list[type] = []

    class _ClassInspectingHTTPHandler(urllib.request.HTTPHandler):
        def do_open(self, http_class, req, **http_conn_args):
            assert isinstance(http_class, type)
            assert issubclass(http_class, http.client.HTTPConnection)
            assert hasattr(http_class, "default_port")
            inspected_classes.append(http_class)
            return super().do_open(http_class, req, **http_conn_args)

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(_ClassInspectingHTTPHandler()),
    )
    try:
        for fn in (
            lambda r: open_credentialed_url(r, timeout=5.0),
            lambda r: open_tls_or_loopback_url(r, timeout=5.0),
            lambda r: urllib.request.urlopen(r, timeout=5.0),
        ):
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/ok")
            with fn(req) as resp:
                assert resp.status == 200
        assert len(inspected_classes) == 3
    finally:
        server.shutdown()


def test_http_503_errors_do_not_retain_open_response_streams_in_provenance_ring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v14 A1-B4: Discarded HTTPError 503 exceptions with open streams are never retained in _EXCEPTION_PROVENANCE_RING."""
    class _TrackableStream(io.BytesIO):
        pass

    class _Http503Handler(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            stream = _TrackableStream(b"service unavailable")
            stream_refs.append(weakref.ref(stream))
            raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", email.message.Message(), stream)

    stream_refs: list[weakref.ReferenceType[_TrackableStream]] = []
    request_refs: list[weakref.ReferenceType[urllib.request.Request]] = []
    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(urllib.request.ProxyHandler({}), _Http503Handler()),
    )

    def _run_151_discarded_503s() -> None:
        callers = (
            lambda r: open_credentialed_url(r, timeout=5.0),
            lambda r: open_tls_or_loopback_url(r, timeout=5.0),
            lambda r: urllib.request.urlopen(r, timeout=5.0),
        )
        for idx in range(151):
            req = urllib.request.Request(f"https://relay.example.test/fail-{idx}", data=b"payload", method="POST")
            request_refs.append(weakref.ref(req))
            try:
                callers[idx % 3](req)
            except urllib.error.HTTPError:
                pass
            del req

    _run_151_discarded_503s()
    gc.collect()
    alive_streams = sum(1 for ref in stream_refs if ref() is not None)
    alive_requests = sum(1 for ref in request_refs if ref() is not None)
    assert alive_streams == 0
    assert alive_requests == 0
    assert len(urllib_security._EXCEPTION_PROVENANCE_RING) == 0


@pytest.mark.parametrize("attach_parent", [False, True])
@pytest.mark.parametrize("parent_opener", [open_credentialed_url, open_tls_or_loopback_url])
@pytest.mark.parametrize("child_opener", [open_credentialed_url, open_tls_or_loopback_url])
def test_prewarmed_executor_post_with_separate_status_handler_never_replays_across_all_openers(
    monkeypatch: pytest.MonkeyPatch,
    attach_parent: bool,
    parent_opener,
    child_opener,
) -> None:
    """Codex v14 A2-B1 Variant B: Prewarmed ThreadPoolExecutor delegating accepted POST + separate HTTPHandler() status GET hitting DNS timeout MUST perform 0 parent retries."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)

    wire_bodies: list[bytes] = []
    post_count = {"n": 0}
    status_dns_calls = {"n": 0}

    class _FakeAcceptedSocket:
        def __init__(self) -> None:
            self._reply = io.BytesIO(
                b"HTTP/1.1 202 Accepted\r\nContent-Length: 17\r\nConnection: close\r\n\r\n"
                b'{"accepted":true}'
            )

        def sendall(self, data: bytes) -> None:
            wire_bodies.append(bytes(data))

        def makefile(self, mode: str = "rb", *_args, **_kwargs):
            return self._reply

        def close(self) -> None:
            pass

    class _InMemoryAcceptedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = _FakeAcceptedSocket()  # type: ignore[assignment]

    class _InnerPostTransport(urllib.request.BaseHandler):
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

    def _timeout_dns(host, port, family=0, type=0, proto=0, flags=0):
        status_dns_calls["n"] += 1
        raise _make_tagged_dns_timeout("localhost")

    monkeypatch.setattr(socket, "getaddrinfo", _timeout_dns)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as prewarmed_executor:
        # Pre-warm worker thread BEFORE entering parent_opener so no Thread.start() fires during http_open.
        assert prewarmed_executor.submit(lambda: "warm").result(timeout=5.0) == "warm"

        class _PrewarmedForwardingHandler(urllib.request.BaseHandler):
            handler_order = 490

            def _send_post_in_prewarmed_worker(self, payload: bytes | None, req_timeout: Any) -> None:
                inner_opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}), _InnerPostTransport()
                )
                monkeypatch.setattr(urllib.request, "_opener", inner_opener)
                inner_post = urllib.request.Request(
                    "http://localhost/push-inner",
                    data=payload,
                    headers={"Authorization": "Bearer secret"},
                    method="POST",
                )
                with child_opener(inner_post, timeout=req_timeout) as resp:
                    resp.read()

            def http_open(self, req):
                prewarmed_executor.submit(
                    self._send_post_in_prewarmed_worker, req.data, req.timeout
                ).result(timeout=10.0)
                separate_http = urllib.request.HTTPHandler()
                status_req = urllib.request.Request(
                    "http://localhost/status",
                    headers={"Host": "localhost"},
                    method="GET",
                )
                status_req.timeout = req.timeout  # type: ignore[attr-defined]
                if attach_parent:
                    separate_http.add_parent(self.parent)
                    status_req = separate_http.http_request(status_req)  # type: ignore[attr-defined]
                return separate_http.http_open(status_req)

        monkeypatch.setattr(
            urllib.request,
            "_opener",
            urllib.request.build_opener(_PrewarmedForwardingHandler()),
        )
        try:
            parent_req = urllib.request.Request(
                "http://localhost/push",
                data=b'{"notification":"prewarmed-once"}',
                headers={"Authorization": "Bearer secret"},
                method="POST",
            )
            with pytest.raises(urllib.error.URLError):
                parent_opener(parent_req, timeout=15.0)

            assert post_count["n"] == 1
            assert b"".join(wire_bodies).count(b'{"notification":"prewarmed-once"}') == 1
            assert status_dns_calls["n"] == 1
            assert slept == []
        finally:
            hb.invalidate_dns_cache()


def test_request_preprocessor_using_fresh_executor_preserves_preconnect_dns_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v14 Hardening: An installed request preprocessor spawning a fresh worker thread for local header computation MUST NOT suppress legitimate pre-connect DNS retry."""
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)

    class _FreshExecutorHeaderSigner(urllib.request.BaseHandler):
        handler_order = 100

        def https_request(self, req):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                sig = ex.submit(lambda: "computed-sig").result(timeout=5.0)
            req.add_unredirected_header("X-Computed-Sig", sig)
            return req

    attempts = {"n": 0}

    class _FirstDnsTimeoutThenOkTransport(urllib.request.BaseHandler):
        handler_order = 490

        def https_open(self, req):
            attempts["n"] += 1
            assert req.get_header("X-computed-sig") == "computed-sig"
            if attempts["n"] == 1:
                raise urllib.error.URLError(_make_tagged_dns_timeout("relay.example.test"))
            resp = urllib.response.addinfourl(io.BytesIO(b'{"ok":true}'), email.message.Message(), req.full_url, code=200)
            resp.msg = "OK"
            return resp

    monkeypatch.setattr(
        urllib.request,
        "_opener",
        urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _FreshExecutorHeaderSigner(),
            _FirstDnsTimeoutThenOkTransport(),
        ),
    )

    for opener_fn in (open_credentialed_url, open_tls_or_loopback_url):
        attempts["n"] = 0
        slept.clear()
        req = urllib.request.Request("https://relay.example.test/v1/push", data=b"{}", method="POST")
        with opener_fn(req, timeout=15.0) as resp:
            assert resp.read() == b'{"ok":true}'
        assert attempts["n"] == 2
        assert slept == [0.25]


def test_stock_http_handler_preconnect_dns_retry_succeeds_under_concurrent_peer_traffic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stock stdlib HTTPHandler pre-connect DNS retry remains immune to concurrent HTTP traffic on unrelated threads."""
    hb = _live_bootstrap()
    hb.invalidate_dns_cache()
    slept: list[float] = []
    monkeypatch.setattr(urllib_security, "_urllib_sleep", lambda s: slept.append(s), raising=False)

    server = _server()
    _RecordingHandler.requests = []
    dns_entered = Event()
    peer_finished = Event()
    dns_calls = {"n": 0}

    def _flaky_localhost_dns(host, port, family=0, type=0, proto=0, flags=0):
        if host == "localhost":
            dns_calls["n"] += 1
            if dns_calls["n"] == 1:
                dns_entered.set()
                assert peer_finished.wait(timeout=5.0)
                raise _make_tagged_dns_timeout("localhost")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]

    monkeypatch.setattr(socket, "getaddrinfo", _flaky_localhost_dns)
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.HTTPHandler()))

    def _unrelated_peer_worker() -> None:
        assert dns_entered.wait(timeout=5.0)
        peer_req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/peer", method="GET")
        with open_credentialed_url(peer_req, timeout=5.0) as peer_resp:
            assert peer_resp.status == 200
        peer_finished.set()

    peer_thread = Thread(target=_unrelated_peer_worker, daemon=True)
    peer_thread.start()
    try:
        req = urllib.request.Request(
            f"http://localhost:{server.server_port}/push",
            data=b'{"msg":"hi"}',
            headers={"Authorization": "Bearer secret"},
            method="POST",
        )
        with open_tls_or_loopback_url(req, timeout=10.0) as resp:
            assert resp.status == 200
        peer_thread.join(timeout=5.0)
        assert dns_calls["n"] == 2
        assert slept == [0.25]
    finally:
        peer_finished.set()
        server.shutdown()
        hb.invalidate_dns_cache()
