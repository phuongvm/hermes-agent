"""Security policy for credential-bearing stdlib urllib requests."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import asyncio
import copy
import functools
import http.client
import logging
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from typing import Any, ClassVar

from agent.proxy_bypass import is_loopback_host

logger = logging.getLogger(__name__)

# Headers safe to forward to a different origin. Everything else is dropped:
# custom provider headers routinely carry credentials under arbitrary names.
_CROSS_ORIGIN_SAFE_HEADERS = frozenset({"accept", "user-agent"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_DNS_TIMEOUT_RETRY_MAX_ATTEMPTS = 1
_DNS_TIMEOUT_RETRY_BACKOFF_S = 0.25
_DNS_TIMEOUT_RETRY_MIN_REMAINING_S = 1.0
_DNS_TIMEOUT_MSG_PREFIX = "DNS resolution timed out for "
_EXCEPTION_PROVENANCE_MAX = 128
_STOCK_HTTP_CONNECTION_CLASSES: tuple[type, ...] = tuple(
    cls
    for cls in (http.client.HTTPConnection, getattr(http.client, "HTTPSConnection", None))
    if isinstance(cls, type)
)
_STOCK_STDLIB_HTTP_HANDLER_CLASSES: tuple[type, ...] = tuple(
    cls
    for cls in (urllib.request.HTTPHandler, getattr(urllib.request, "HTTPSHandler", None))
    if isinstance(cls, type)
)
_urllib_clock = time.monotonic
_urllib_sleep = time.sleep
_ATTEMPT_PROVENANCE_LOCAL = threading.local()
_ATTEMPT_HOOK_LOCK = threading.Lock()
_EXCEPTION_PROVENANCE_LOCK = threading.Lock()
_ACTIVE_OPEN_WITH_COUNT = 0
_TRANSPORT_ACTIVITY_LOCK = threading.Lock()
_TRANSPORT_ACTIVITY_SEQ = 0


@dataclass(frozen=True, slots=True)
class _ExceptionProvenanceRecord:
    """Named provenance record tracking the originating opener and thread of a DNS timeout."""

    exception: BaseException
    opener_id: int
    thread_ident: int
    terminal: bool


_EXCEPTION_PROVENANCE_RING: OrderedDict[int, _ExceptionProvenanceRecord] = OrderedDict()


def _bump_transport_activity_seq() -> int:
    global _TRANSPORT_ACTIVITY_SEQ
    with _TRANSPORT_ACTIVITY_LOCK:
        _TRANSPORT_ACTIVITY_SEQ += 1
        return _TRANSPORT_ACTIVITY_SEQ


def _get_transport_activity_seq() -> int:
    with _TRANSPORT_ACTIVITY_LOCK:
        return _TRANSPORT_ACTIVITY_SEQ


def url_origin(url: str) -> tuple[str, str, int | None]:
    """Return a normalized (scheme, hostname, effective port) origin."""
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    # ``parsed.port`` raises ValueError on malformed ports — let that fail the
    # request closed instead of collapsing it to a default.
    port = parsed.port
    return scheme, (parsed.hostname or "").lower().rstrip("."), port if port is not None else _DEFAULT_PORTS.get(scheme)


def require_tls_or_loopback(url: str) -> str:
    """Return ``url`` if a credential may be sent to it, else raise ``ValueError``.

    ``https``/``wss`` go anywhere; plaintext ``http``/``ws`` only to a loopback host (a local
    connector in development or tests), so a bearer or a minted secret never crosses the
    network unencrypted. Same rule as the RoomLink and Bitwarden endpoint checks."""
    parsed = urllib.parse.urlsplit(url or "")
    scheme = parsed.scheme.lower()
    if scheme in ("https", "wss") or (scheme in ("http", "ws") and is_loopback_host(parsed.hostname)):
        return url
    raise ValueError(
        f"{scheme or '(no scheme)'}://{parsed.hostname or ''} must use https:// or wss:// "
        "(plaintext http:// and ws:// are accepted only for localhost)"
    )


def dials_loopback(url: str) -> bool:
    """True when ``url``'s host reaches loopback as urllib dials it: ``localhost`` (``localhost.``
    too) or an exact loopback IP literal. ``127.0.0.1.`` is not a literal: it goes to the resolver."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in ("localhost", "localhost.") or is_loopback_host(host)


def _credential_scope(url: str) -> tuple[tuple[str, str, int | None], bool]:
    """The origin plus, for plaintext ``http://``, whether the hop goes direct or through the
    installed proxy: ``127.0.0.1`` and ``127.0.0.1.`` share an origin but only the first skips
    the proxy, so headers kept across that redirect would reach the proxy in clear text."""
    origin = url_origin(url)
    return origin, origin[0] == "http" and dials_loopback(url)


def _strip_headers(request, keep: frozenset[str]) -> None:
    """Drop every header on *request* whose lowercased name is not in *keep*."""
    for name, _value in list(request.header_items()):
        if name.lower() not in keep:
            request.remove_header(name)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib would repeat the request's headers, ``Authorization``
    included, to wherever the reply points. The 3xx reply surfaces as an ``HTTPError``."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SafeCredentialRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Preserve request headers only while redirects stay on one origin, reached the same way: a
    plaintext ``http://`` hop that skips the proxy (``dials_loopback``) and one that does not differ."""

    def __init__(
        self, original_url: str, *, cross_origin_safe_headers: Iterable[str] = _CROSS_ORIGIN_SAFE_HEADERS
    ) -> None:
        self._original_scope = _credential_scope(original_url)
        self._cross_origin_safe_headers = frozenset(str(name).lower() for name in cross_origin_safe_headers)
        self._redirect_seen = False

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._redirect_seen = True
        # Let urllib enforce status/method semantics first (notably 307/308).
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None

        # Allowlist rather than guessing credential header names: normalize_extra_headers
        # permits arbitrary secret-bearing names.
        if _credential_scope(urllib.parse.urljoin(req.full_url, newurl)) != self._original_scope:
            _strip_headers(redirected, self._cross_origin_safe_headers)
        return redirected


class _TlsOrLoopbackRedirectHandler(SafeCredentialRedirectHandler):
    """Refuse a redirect hop that fails ``require_tls_or_loopback`` or leaves ``https://``.

    Header stripping protects the request, not the reply: a caller that stores what the
    server answers (a minted relay secret) may only accept it from a hop it could have sent
    the request to."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._redirect_seen = True
        target = urllib.parse.urljoin(req.full_url, newurl)
        try:
            require_tls_or_loopback(target)
            scheme, host, _port = url_origin(target)
            if url_origin(req.full_url)[0] == "https" and scheme != "https":
                raise ValueError(f"{scheme}://{host} leaves https://")
        except ValueError as exc:
            fp.close()
            raise urllib.error.URLError(f"redirect refused: {exc}") from exc
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _AttemptBoundaryTracker(urllib.request.BaseHandler):
    """Track whether an opener attempt crossed the pre-connect boundary of its initial request."""

    # -inf placed first in handlers runs before every installed request/response processor.
    handler_order: ClassVar[Any] = float("-inf")

    def __init__(self, original_url: str) -> None:
        self._expected_url = original_url
        self._expected_method = ""
        self._active_wire_request: urllib.request.Request | None = None
        self._requests_started = 0
        self._transport_dials = 0
        self._response_received = False
        self._foreign_request_seen = False
        self._bytes_sent = False

    def bind_attempt_request(self, request: urllib.request.Request) -> None:
        self._expected_url = request.full_url
        self._expected_method = request.get_method()
        self._active_wire_request = request
        self._requests_started = 0
        self._transport_dials = 0
        self._response_received = False
        self._foreign_request_seen = False
        self._bytes_sent = False

    def record_sanitized_wire_request(self, request: urllib.request.Request) -> None:
        if (
            self._requests_started == 1
            and not self._response_received
            and request.full_url == self._expected_url
            and request.get_method() == self._expected_method
        ):
            self._active_wire_request = request

    def matches_active_wire_request(self, request: urllib.request.Request) -> bool:
        return (
            self._requests_started == 1
            and not self._response_received
            and not self._foreign_request_seen
            and not self._bytes_sent
            and request is self._active_wire_request
            and request.full_url == self._expected_url
            and request.get_method() == self._expected_method
        )

    def mark_foreign_request(self) -> None:
        self._foreign_request_seen = True

    def clear_attempt_references(self) -> None:
        self._active_wire_request = None

    def record_bytes_sent(self) -> None:
        self._bytes_sent = True

    def passed_preconnect_boundary(self) -> bool:
        return (
            self._response_received
            or self._requests_started > 1
            or self._foreign_request_seen
            or self._bytes_sent
        )

    def _on_request(self, request: urllib.request.Request):
        self._requests_started += 1
        return request

    def _on_response(self, _request: urllib.request.Request, response):
        self._response_received = True
        _bump_transport_activity_seq()
        return response

    http_request = _on_request
    https_request = _on_request
    http_response = _on_response
    https_response = _on_response


class _CrossOriginRequestSanitizer(urllib.request.BaseHandler):
    """Strip headers after installed request processors have run."""

    # Request processors run in ascending order; infinity keeps this last so an
    # installed cookie/auth/instrumentation processor cannot re-add a secret after
    # the redirect handler sanitized the new Request (stable sort keeps this
    # appended handler after another infinity-ordered one).
    handler_order: ClassVar[Any] = float("inf")

    def __init__(self, original_url: str, *, tracker: _AttemptBoundaryTracker | None = None) -> None:
        self._original_scope = _credential_scope(original_url)
        self._tracker = tracker

    def _sanitize(self, request: urllib.request.Request):
        if _credential_scope(request.full_url) != self._original_scope:
            _strip_headers(request, _CROSS_ORIGIN_SAFE_HEADERS)
        if self._tracker is not None:
            self._tracker.record_sanitized_wire_request(request)
        return request

    http_request = _sanitize
    https_request = _sanitize


def _resolved_https_context() -> ssl.SSLContext | None:
    """TLS context for Hermes-owned urllib openers.

    None means "use urllib's default", which — with the OS trust store
    installed process-wide — already verifies against the platform's
    certificates. There is nothing to resolve here any more.
    """
    from agent.ssl_verify import install_truststore

    install_truststore()
    return None


def _with_loopback_bypass(handler):
    cloned = copy.copy(handler)
    if isinstance(cloned, urllib.request.ProxyHandler) and hasattr(cloned, "http_open"):
        proxy_http_open = cloned.http_open

        def http_open(request):
            if dials_loopback(request.full_url):
                return None
            return proxy_http_open(request)

        cloned.http_open = http_open
    return cloned


def _is_stock_stdlib_transport(handler: Any) -> bool:
    cls = type(handler)
    if not any(cls is stock_cls for stock_cls in _STOCK_STDLIB_HTTP_HANDLER_CLASSES):
        return False
    inst_vars = vars(handler)
    return not any(attr in inst_vars for attr in ("http_open", "https_open", "do_open"))


def _is_stock_http_connection_class(http_class: Any) -> bool:
    return any(http_class is stock_cls for stock_cls in _STOCK_HTTP_CONNECTION_CLASSES)


def _secure_opener_from_installed_policy(original_url: str, *, ssl_context=None, redirect_handler=None):
    """Clone the installed opener's handlers, replacing redirect policy only.

    Each plaintext ``http://`` hop to a loopback host is opened without a proxy: its headers
    travel in clear text, so they go to the local server itself, never to a proxy on the way.
    Every other hop, including a redirect from loopback to a remote host, keeps the
    installed proxy policy.

    When ``ssl_context`` is provided, the cloned HTTPS handler is replaced with
    one bound to that context so per-provider TLS settings (``ssl_ca_cert`` /
    ``ssl_verify``) apply to this request. When it is None, Hermes-owned
    openers verify against the OS trust store; an application-installed
    opener's TLS policy is preserved unchanged.
    """
    installed = getattr(urllib.request, "_opener", None)
    if installed is None:
        context = _resolved_https_context()
        installed = urllib.request.build_opener(*([] if context is None else [urllib.request.HTTPSHandler(context=context)]))

    _https_handler_cls = getattr(urllib.request, "HTTPSHandler", None)
    replace_https = ssl_context is not None and _https_handler_cls is not None
    tracker = _AttemptBoundaryTracker(original_url)
    handlers: list[Any] = [tracker]
    handlers.extend(
        _with_loopback_bypass(handler)
        for handler in getattr(installed, "handlers", ())
        if not isinstance(handler, urllib.request.HTTPRedirectHandler)
        and not (replace_https and isinstance(handler, _https_handler_cls))
    )
    if not any(isinstance(handler, urllib.request.ProxyHandler) for handler in handlers):
        handlers.append(_with_loopback_bypass(urllib.request.ProxyHandler()))
    if replace_https:
        handlers.append(_https_handler_cls(context=ssl_context))
    handlers.append(redirect_handler or SafeCredentialRedirectHandler(original_url))
    handlers.append(_CrossOriginRequestSanitizer(original_url, tracker=tracker))
    secured = urllib.request.build_opener(*handlers)
    # OpenerDirector injects addheaders after request processors (bypassing the
    # sanitizer on redirects), so carry them on the initial request instead.
    secured._hermes_initial_addheaders = list(getattr(installed, "addheaders", ()))
    secured.addheaders = []
    return secured


def open_credentialed_url(
    request: urllib.request.Request,
    *,
    timeout: float,
    opener_factory: Callable[..., Any] | None = None,
    ssl_context=None,
):
    """Open a request without forwarding credentials across origins.

    The default preserves an application-installed opener's proxy, TLS,
    cookies, custom protocol handlers, and instrumentation while replacing its
    redirect handler. ``opener_factory`` is an explicit test seam; security is
    never disabled based on global ``urlopen`` identity.

    ``ssl_context`` (an ``ssl.SSLContext``) overrides the HTTPS handler's TLS
    policy for this request only. It is used to honor a custom provider's
    ``ssl_ca_cert`` / ``ssl_verify`` on the ``/models`` discovery path, which
    otherwise falls back to the process-wide platform trust store
    (``agent.ssl_verify.install_truststore``).
    """
    if opener_factory is None:
        return _open_with(_secure_opener_from_installed_policy(request.full_url, ssl_context=ssl_context), request, timeout)
    return opener_factory(SafeCredentialRedirectHandler(request.full_url)).open(request, timeout=timeout)


def open_tls_or_loopback_url(request: urllib.request.Request, *, timeout: float):
    """``open_credentialed_url`` for a request whose reply is stored as a credential.

    The URL and every redirect hop must pass ``require_tls_or_loopback`` and a redirect never
    leaves ``https://``, so neither the request nor the reply crosses the network in clear
    text. A refusal raises ``urllib.error.URLError`` before anything is sent to that hop."""
    try:
        require_tls_or_loopback(request.full_url)
    except ValueError as exc:
        raise urllib.error.URLError(str(exc)) from exc
    redirects = _TlsOrLoopbackRedirectHandler(request.full_url)
    return _open_with(_secure_opener_from_installed_policy(request.full_url, redirect_handler=redirects), request, timeout)


class _AttemptProvenanceFrame:
    """Thread-local per-attempt provenance guard watching transport dials, sends, and nested opens."""

    __slots__ = (
        "bytes_sent",
        "expected_method",
        "foreign_request_seen",
        "nested_open_seen",
        "opener",
        "owned_http_handler_ids",
        "primary_do_open_count",
        "root_open_seen",
        "stock_http_handler_ids",
        "tracker",
        "transport_activity_seq_start",
        "unconnected_send_count",
        "verified_stock_do_open_exc",
    )

    def __init__(self, opener: Any, request: urllib.request.Request) -> None:
        self.opener = opener
        self.expected_method = request.get_method()
        self.tracker = _find_opener_attempt_tracker(opener)
        opener_handlers = getattr(opener, "handlers", ())
        self.owned_http_handler_ids = frozenset(
            id(h) for h in opener_handlers if isinstance(h, urllib.request.AbstractHTTPHandler)
        )
        self.stock_http_handler_ids = frozenset(
            id(h) for h in opener_handlers if _is_stock_stdlib_transport(h)
        )
        self.root_open_seen = False
        self.nested_open_seen = False
        self.bytes_sent = False
        self.foreign_request_seen = False
        self.primary_do_open_count = 0
        self.unconnected_send_count = 0
        self.transport_activity_seq_start = _get_transport_activity_seq()
        self.verified_stock_do_open_exc: urllib.error.URLError | None = None


def _find_opener_attempt_tracker(opener: Any) -> _AttemptBoundaryTracker | None:
    for handler in getattr(opener, "handlers", ()):
        if isinstance(handler, _AttemptBoundaryTracker):
            return handler
    return None


def _record_opener_open_on_stack(opener_instance: Any) -> None:
    seq = _bump_transport_activity_seq()
    stack = getattr(_ATTEMPT_PROVENANCE_LOCAL, "stack", None)
    if not stack:
        return
    for ancestor in stack[:-1]:
        ancestor.nested_open_seen = True
    frame = stack[-1]
    if opener_instance is frame.opener and not frame.root_open_seen:
        frame.root_open_seen = True
        frame.transport_activity_seq_start = seq
    else:
        frame.nested_open_seen = True


def _mark_stack_bytes_sent() -> None:
    stack = getattr(_ATTEMPT_PROVENANCE_LOCAL, "stack", None)
    if not stack:
        return
    for active_frame in stack:
        active_frame.bytes_sent = True
        if active_frame.tracker is not None:
            active_frame.tracker.record_bytes_sent()


def _begin_tracked_do_open(
    handler_self: Any,
    req: urllib.request.Request,
) -> tuple[_AttemptProvenanceFrame | None, bool]:
    stack = getattr(_ATTEMPT_PROVENANCE_LOCAL, "stack", None)
    if not stack:
        _bump_transport_activity_seq()
        return None, False
    top = stack[-1]
    is_primary = (
        id(handler_self) in top.owned_http_handler_ids
        and top.primary_do_open_count == 0
        and not top.nested_open_seen
        and not top.bytes_sent
        and not top.foreign_request_seen
        and top.tracker is not None
        and top.tracker.matches_active_wire_request(req)
    )
    if not is_primary:
        for active_frame in stack:
            active_frame.foreign_request_seen = True
        if top.tracker is not None:
            top.tracker.mark_foreign_request()
        _bump_transport_activity_seq()
        return None, False
    top.primary_do_open_count += 1
    pre_clean = _get_transport_activity_seq() == top.transport_activity_seq_start
    return top, pre_clean


def _finish_primary_do_open_failure(
    frame: _AttemptProvenanceFrame,
    handler_self: Any,
    http_class: Any,
    exc: urllib.error.URLError,
    *,
    pre_clean: bool,
) -> None:
    if (
        pre_clean
        and id(handler_self) in frame.stock_http_handler_ids
        and _is_stock_http_connection_class(http_class)
        and not frame.bytes_sent
        and not frame.foreign_request_seen
        and not frame.nested_open_seen
        and (frame.tracker is None or not frame.tracker.passed_preconnect_boundary())
    ):
        frame.verified_stock_do_open_exc = exc


def _before_http_connection_send(conn: Any) -> None:
    if getattr(conn, "sock", None) is not None:
        _mark_stack_bytes_sent()
        _bump_transport_activity_seq()
        return
    stack = getattr(_ATTEMPT_PROVENANCE_LOCAL, "stack", None)
    if not stack:
        return
    top = stack[-1]
    top.unconnected_send_count += 1
    conn_method = getattr(conn, "_method", None)
    if top.unconnected_send_count > 1 or (
        isinstance(conn_method, str)
        and top.expected_method
        and conn_method.upper() != top.expected_method.upper()
    ):
        for active_frame in stack:
            active_frame.foreign_request_seen = True
        if top.tracker is not None:
            top.tracker.mark_foreign_request()
        _bump_transport_activity_seq()


def _after_http_connection_send(conn: Any) -> None:
    if getattr(conn, "sock", None) is not None:
        _mark_stack_bytes_sent()
        _bump_transport_activity_seq()


def _is_dns_timeout_reason(reason: Any) -> bool:
    if not isinstance(reason, TimeoutError):
        return False
    return bool(
        getattr(reason, "_hermes_dns_timeout", False)
        or getattr(reason, "_hermes_dns_host", None) is not None
        or str(reason).startswith(_DNS_TIMEOUT_MSG_PREFIX)
    )


def _enter_open_with_provenance_scope() -> None:
    global _ACTIVE_OPEN_WITH_COUNT
    with _EXCEPTION_PROVENANCE_LOCK:
        _ACTIVE_OPEN_WITH_COUNT += 1


def _exit_open_with_provenance_scope() -> None:
    global _ACTIVE_OPEN_WITH_COUNT
    with _EXCEPTION_PROVENANCE_LOCK:
        _ACTIVE_OPEN_WITH_COUNT = max(0, _ACTIVE_OPEN_WITH_COUNT - 1)
        if _ACTIVE_OPEN_WITH_COUNT == 0:
            _EXCEPTION_PROVENANCE_RING.clear()


def _record_single_exc_origin_locked(
    err: BaseException,
    opener_id: int,
    thread_ident: int,
    *,
    terminal: bool,
) -> None:
    key = id(err)
    existing = _EXCEPTION_PROVENANCE_RING.get(key)
    if existing is not None and existing.exception is err:
        _EXCEPTION_PROVENANCE_RING.move_to_end(key)
        if terminal and not existing.terminal:
            _EXCEPTION_PROVENANCE_RING[key] = _ExceptionProvenanceRecord(
                exception=err,
                opener_id=existing.opener_id,
                thread_ident=existing.thread_ident,
                terminal=True,
            )
        return
    _EXCEPTION_PROVENANCE_RING.pop(key, None)
    while len(_EXCEPTION_PROVENANCE_RING) >= _EXCEPTION_PROVENANCE_MAX:
        _EXCEPTION_PROVENANCE_RING.popitem(last=False)
    _EXCEPTION_PROVENANCE_RING[key] = _ExceptionProvenanceRecord(
        exception=err,
        opener_id=opener_id,
        thread_ident=thread_ident,
        terminal=terminal,
    )


def _record_urlerror_provenance(exc: urllib.error.URLError, opener_instance: Any, *, terminal: bool) -> None:
    if isinstance(exc, urllib.error.HTTPError):
        return
    reason = getattr(exc, "reason", None)
    if not _is_dns_timeout_reason(reason):
        return
    opener_id = id(opener_instance)
    thread_ident = threading.get_ident()
    with _EXCEPTION_PROVENANCE_LOCK:
        if _ACTIVE_OPEN_WITH_COUNT <= 0:
            return
        _record_single_exc_origin_locked(exc, opener_id, thread_ident, terminal=terminal)
        if isinstance(reason, BaseException):
            _record_single_exc_origin_locked(reason, opener_id, thread_ident, terminal=terminal)


def _lookup_exc_provenance_locked(err: BaseException) -> _ExceptionProvenanceRecord | None:
    entry = _EXCEPTION_PROVENANCE_RING.get(id(err))
    if entry is not None and entry.exception is err:
        return entry
    return None


def _exception_owned_by_current_attempt(exc: urllib.error.URLError, opener: Any) -> bool:
    opener_id = id(opener)
    current_tid = threading.get_ident()
    reason = getattr(exc, "reason", None)
    with _EXCEPTION_PROVENANCE_LOCK:
        records = [_lookup_exc_provenance_locked(exc)]
        if isinstance(reason, BaseException):
            records.append(_lookup_exc_provenance_locked(reason))
    for rec in records:
        if rec is None:
            continue
        if rec.terminal or rec.opener_id != opener_id or rec.thread_ident != current_tid:
            return False
    return getattr(reason, "_hermes_origin_thread_ident", current_tid) == current_tid


def _install_opener_open_hook_locked() -> None:
    if getattr(urllib.request.OpenerDirector.open, "_hermes_attempt_hook", False):
        return
    orig_open = urllib.request.OpenerDirector.open

    @functools.wraps(orig_open)
    def _tracked_opener_open(self, *args, **kwargs):
        _record_opener_open_on_stack(self)
        try:
            response = orig_open(self, *args, **kwargs)
        except urllib.error.URLError as exc:
            _record_urlerror_provenance(exc, self, terminal=False)
            raise
        _bump_transport_activity_seq()
        return response

    _tracked_opener_open._hermes_attempt_hook = True  # type: ignore[attr-defined]
    urllib.request.OpenerDirector.open = _tracked_opener_open  # type: ignore[method-assign]


def _install_do_open_hook_locked() -> None:
    if getattr(urllib.request.AbstractHTTPHandler.do_open, "_hermes_attempt_hook", False):
        return
    orig_do_open = urllib.request.AbstractHTTPHandler.do_open

    @functools.wraps(orig_do_open)
    def _tracked_do_open(self, http_class, req, **http_conn_args):
        top, pre_clean = _begin_tracked_do_open(self, req)
        if top is None:
            return orig_do_open(self, http_class, req, **http_conn_args)
        try:
            return orig_do_open(self, http_class, req, **http_conn_args)
        except urllib.error.URLError as exc:
            _finish_primary_do_open_failure(top, self, http_class, exc, pre_clean=pre_clean)
            raise

    _tracked_do_open._hermes_attempt_hook = True  # type: ignore[attr-defined]
    urllib.request.AbstractHTTPHandler.do_open = _tracked_do_open  # type: ignore[method-assign]


def _install_http_send_hook_locked() -> None:
    if getattr(http.client.HTTPConnection.send, "_hermes_attempt_hook", False):
        return
    orig_send = http.client.HTTPConnection.send

    @functools.wraps(orig_send)
    def _instance_send(self, data):
        _before_http_connection_send(self)
        try:
            return orig_send(self, data)
        finally:
            _after_http_connection_send(self)

    _instance_send._hermes_attempt_hook = True  # type: ignore[attr-defined]
    http.client.HTTPConnection.send = _instance_send  # type: ignore[method-assign]


def _ensure_attempt_provenance_hooks() -> None:
    if (
        getattr(urllib.request.OpenerDirector.open, "_hermes_attempt_hook", False)
        and getattr(urllib.request.AbstractHTTPHandler.do_open, "_hermes_attempt_hook", False)
        and getattr(http.client.HTTPConnection.send, "_hermes_attempt_hook", False)
    ):
        return
    with _ATTEMPT_HOOK_LOCK:
        _install_opener_open_hook_locked()
        _install_do_open_hook_locked()
        _install_http_send_hook_locked()


def _run_tracked_open_attempt(
    opener: Any,
    request: urllib.request.Request,
    timeout: Any,
    frame: _AttemptProvenanceFrame,
):
    _ensure_attempt_provenance_hooks()
    stack = getattr(_ATTEMPT_PROVENANCE_LOCAL, "stack", None)
    if stack is None:
        stack = []
        _ATTEMPT_PROVENANCE_LOCAL.stack = stack
    for ancestor in stack:
        ancestor.nested_open_seen = True
    stack.append(frame)
    try:
        return opener.open(request, timeout=timeout)
    finally:
        if stack and stack[-1] is frame:
            stack.pop()
        elif frame in stack:
            stack.remove(frame)


def _on_running_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _opener_passed_preconnect_boundary(
    opener: Any,
    frame: _AttemptProvenanceFrame,
    exc: urllib.error.URLError,
) -> bool:
    if frame.nested_open_seen or frame.bytes_sent or frame.foreign_request_seen:
        return True
    for handler in getattr(opener, "handlers", ()):
        if isinstance(handler, SafeCredentialRedirectHandler) and handler._redirect_seen:
            return True
        if isinstance(handler, _AttemptBoundaryTracker) and handler.passed_preconnect_boundary():
            return True
    if frame.verified_stock_do_open_exc is exc:
        return False
    return _get_transport_activity_seq() != frame.transport_activity_seq_start


def _bind_opener_attempt_trackers(opener: Any, request: urllib.request.Request) -> None:
    for handler in getattr(opener, "handlers", ()):
        if isinstance(handler, _AttemptBoundaryTracker):
            handler.bind_attempt_request(request)


def _clear_opener_attempt_trackers(opener: Any) -> None:
    for handler in getattr(opener, "handlers", ()):
        if isinstance(handler, _AttemptBoundaryTracker):
            handler.clear_attempt_references()


def _normalize_dns_host(host: Any) -> str:
    if not isinstance(host, str):
        return ""
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned.lower().rstrip(".")


def _is_pre_connect_dns_timeout_for_host(exc: urllib.error.URLError, expected_host: str) -> bool:
    if not expected_host:
        return False
    reason = getattr(exc, "reason", None)
    if not isinstance(reason, TimeoutError):
        return False
    tagged_host = getattr(reason, "_hermes_dns_host", None)
    if tagged_host is not None:
        timed_out_host = _normalize_dns_host(tagged_host)
    else:
        msg = str(reason)
        if not msg.startswith(_DNS_TIMEOUT_MSG_PREFIX):
            return False
        timed_out_host = _normalize_dns_host(msg[len(_DNS_TIMEOUT_MSG_PREFIX):])
    return bool(timed_out_host) and timed_out_host == expected_host


def _is_replayable_request(request: urllib.request.Request) -> bool:
    data = request.data
    return data is None or isinstance(data, (bytes, bytearray, memoryview))


def _clear_host_dns_timeout_negative_cache(host: str) -> None:
    try:
        import hermes_bootstrap
    except ImportError:
        return
    clear_fn = getattr(hermes_bootstrap, "clear_dns_timeout_negative_cache", None)
    if callable(clear_fn):
        clear_fn(host)


def _is_eligible_for_dns_retry(
    opener: Any,
    frame: _AttemptProvenanceFrame,
    request: urllib.request.Request,
    exc: urllib.error.URLError,
    expected_host: str,
) -> bool:
    if _on_running_event_loop():
        return False
    if not _exception_owned_by_current_attempt(exc, opener):
        return False
    if _opener_passed_preconnect_boundary(opener, frame, exc):
        return False
    if not _is_pre_connect_dns_timeout_for_host(exc, expected_host):
        return False
    return _is_replayable_request(request)


def _compute_post_backoff_retry_timeout(
    deadline: float | None,
    timeout: Any,
) -> tuple[bool, Any]:
    if deadline is not None:
        remaining = deadline - _urllib_clock()
        if remaining < (_DNS_TIMEOUT_RETRY_BACKOFF_S + _DNS_TIMEOUT_RETRY_MIN_REMAINING_S):
            return False, None
    _urllib_sleep(_DNS_TIMEOUT_RETRY_BACKOFF_S)
    if deadline is not None:
        retry_timeout = deadline - _urllib_clock()
        if retry_timeout < _DNS_TIMEOUT_RETRY_MIN_REMAINING_S:
            return False, None
        return True, retry_timeout
    return True, timeout


def _open_with(opener, request: urllib.request.Request, timeout: float):
    """Open ``request`` with a cloned opener, carrying its ``addheaders`` on the first hop only."""
    for name, value in getattr(opener, "_hermes_initial_addheaders", ()):
        if not request.has_header(name):
            request.add_header(name, value)

    is_bool_timeout = isinstance(timeout, bool)
    is_numeric_timeout = isinstance(timeout, (int, float)) and not is_bool_timeout
    has_numeric_timeout = is_numeric_timeout and timeout > 0
    deadline = (_urllib_clock() + float(timeout)) if has_numeric_timeout else None
    try:
        expected_host = url_origin(request.full_url)[1]
    except ValueError:
        expected_host = ""

    attempt = 0
    current_timeout = timeout
    _enter_open_with_provenance_scope()
    try:
        while True:
            _bind_opener_attempt_trackers(opener, request)
            frame = _AttemptProvenanceFrame(opener, request)
            try:
                return _run_tracked_open_attempt(opener, request, current_timeout, frame)
            except urllib.error.HTTPError:
                raise
            except urllib.error.URLError as exc:
                eligible = (
                    attempt < _DNS_TIMEOUT_RETRY_MAX_ATTEMPTS
                    and not is_bool_timeout
                    and not (is_numeric_timeout and not has_numeric_timeout)
                    and _is_eligible_for_dns_retry(opener, frame, request, exc, expected_host)
                )
                frame.verified_stock_do_open_exc = None
                if not eligible:
                    _record_urlerror_provenance(exc, opener, terminal=True)
                    raise
                budget_ok, retry_timeout = _compute_post_backoff_retry_timeout(deadline, timeout)
                if not budget_ok:
                    _record_urlerror_provenance(exc, opener, terminal=True)
                    raise
                _clear_host_dns_timeout_negative_cache(expected_host)
                logger.warning(
                    "[URLLIB_DNS_RETRY] host=%s remaining_s=%.2f",
                    expected_host,
                    retry_timeout if has_numeric_timeout else -1.0,
                )
                attempt += 1
                current_timeout = retry_timeout
    finally:
        _clear_opener_attempt_trackers(opener)
        _exit_open_with_provenance_scope()


__all__ = [
    "SafeCredentialRedirectHandler",
    "open_credentialed_url",
    "open_tls_or_loopback_url",
    "require_tls_or_loopback",
    "url_origin",
]
