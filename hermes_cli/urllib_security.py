"""Security policy for credential-bearing stdlib urllib requests."""

from __future__ import annotations

from dataclasses import dataclass
import array
import asyncio
import copy
import gc
import http.client
import logging
import socket
import ssl
import sys
import time
import types
import urllib.error
import urllib.parse
import urllib.request
import weakref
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
_HTTPS_HANDLER_CLS = getattr(urllib.request, "HTTPSHandler", None)
_ORIG_ABSTRACT_DO_OPEN = urllib.request.AbstractHTTPHandler.do_open
_ORIG_HTTP_HANDLER_OPEN = urllib.request.HTTPHandler.http_open
_ORIG_HTTPS_HANDLER_OPEN = getattr(_HTTPS_HANDLER_CLS, "https_open", None) if _HTTPS_HANDLER_CLS is not None else None
_BASE_HANDLER_RAW_DICT_DESCR = vars(urllib.request.BaseHandler)["__dict__"]
_BASE_HANDLER_RAW_DICT_GET = _BASE_HANDLER_RAW_DICT_DESCR.__get__
_ORIG_PROXY_HANDLER_OPEN = urllib.request.ProxyHandler.proxy_open
_ORIG_PROXY_LAMBDA_CODE = vars(urllib.request.ProxyHandler({"http": "http://127.0.0.1"}))["http_open"].__code__
_TRANSPORT_HANDLER_FORBIDDEN_ATTRS = frozenset(
    {
        "http_open",
        "https_open",
        "default_open",
        "do_open",
        "do_request_",
        "http_request",
        "https_request",
        "http_response",
        "https_response",
    }
)
_STOCK_HTTP_CONNECTION_CLASSES: tuple[type, ...] = tuple(
    cls
    for cls in (http.client.HTTPConnection, getattr(http.client, "HTTPSConnection", None))
    if isinstance(cls, type)
)
_urllib_clock = time.monotonic
_urllib_sleep = time.sleep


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
        self._armed = False
        self._bound_request: urllib.request.Request | None = None
        self._expected_url = original_url
        self._expected_method = ""
        self._active_wire_request: urllib.request.Request | None = None
        self._requests_started = 0
        self._response_received = False

    def arm_attempt(self, request: urllib.request.Request) -> None:
        self._armed = True
        self._bound_request = request
        self._expected_url = ""
        self._expected_method = ""
        self._active_wire_request = None
        self._requests_started = 0
        self._response_received = False

    def record_sanitized_wire_request(self, request: urllib.request.Request) -> None:
        if not self._armed:
            return
        if self._requests_started == 1 and not self._response_received and self._bound_request is not None:
            sig = _extract_passive_replayable_signature(request)
            if sig is not None and sig == (self._expected_url, self._expected_method):
                self._active_wire_request = request
                return
        self._active_wire_request = None

    def matches_active_wire_request(self, request: urllib.request.Request) -> bool:
        if (
            not self._armed
            or self._requests_started != 1
            or self._response_received
            or request is not self._active_wire_request
        ):
            return False
        sig = _extract_passive_replayable_signature(request)
        return sig is not None and sig == (self._expected_url, self._expected_method)

    def clear_attempt_references(self) -> None:
        self._armed = False
        self._bound_request = None
        self._active_wire_request = None

    def passed_preconnect_boundary(self) -> bool:
        return not self._armed or self._response_received or self._requests_started != 1

    def _on_request(self, request: urllib.request.Request):
        if not self._armed:
            return request
        self._requests_started += 1
        if self._requests_started == 1 and request is self._bound_request:
            sig = _extract_passive_replayable_signature(request)
            if sig is not None:
                self._expected_url, self._expected_method = sig
                self._active_wire_request = request
                return request
        self._active_wire_request = None
        return request

    def _on_response(self, _request: urllib.request.Request, response):
        if self._armed:
            self._response_received = True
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


def _is_stock_proxy_open_lambda(handler: Any, scheme_prefix: str, fn: Any) -> bool:
    if type(fn) is not types.FunctionType:
        return False
    if fn.__code__ is not _ORIG_PROXY_LAMBDA_CODE or fn.__closure__ is not None or vars(fn):
        return False
    defaults = fn.__defaults__
    if type(defaults) is not tuple or len(defaults) != 3:
        return False
    proxy_url, proxy_type, bound_meth = defaults
    return (
        type(proxy_url) is str
        and type(proxy_type) is str
        and proxy_type == scheme_prefix
        and type(bound_meth) is types.MethodType
        and bound_meth.__self__ is handler
        and bound_meth.__func__ is _ORIG_PROXY_HANDLER_OPEN
    )


def _is_unmodified_stock_proxy_handler(handler: Any) -> bool:
    if (
        type(handler) is not urllib.request.ProxyHandler
        or urllib.request.ProxyHandler.proxy_open is not _ORIG_PROXY_HANDLER_OPEN
    ):
        return False
    try:
        inst_vars = _BASE_HANDLER_RAW_DICT_GET(handler)
        if type(inst_vars) is not dict or vars(handler) is not inst_vars:
            return False
    except Exception:  # health: allow BLE001 -- fail closed if raw ProxyHandler dictionary inspection raises
        return False
    for attr, val in inst_vars.items():
        if type(attr) is not str:
            return False
        if attr == "proxies":
            if type(val) is not dict:
                return False
            continue
        if attr == "parent":
            if val is not None and type(val) is not urllib.request.OpenerDirector:
                return False
            continue
        if attr == "proxy_open" or not attr.endswith("_open"):
            return False
        if not _is_stock_proxy_open_lambda(handler, attr[:-5], val):
            return False
    return True


def _with_loopback_bypass(handler):
    is_stock_proxy = _is_unmodified_stock_proxy_handler(handler)
    cloned = copy.copy(handler)
    if isinstance(cloned, urllib.request.ProxyHandler) and hasattr(cloned, "http_open"):
        proxy_http_open = cloned.http_open

        def http_open(request):
            if dials_loopback(request.full_url):
                return None
            return proxy_http_open(request)

        cloned.http_open = http_open
    if is_stock_proxy:
        cloned._hermes_stock_proxy = True  # type: ignore[attr-defined]
    return cloned


def _handler_vars_lack_transport_overrides(handler: Any) -> bool:
    try:
        inst_vars = _BASE_HANDLER_RAW_DICT_GET(handler)
        if type(inst_vars) is not dict or vars(handler) is not inst_vars:
            return False
    except Exception:  # health: allow BLE001 -- fail closed if raw transport handler dictionary inspection raises
        return False
    for attr, _val in inst_vars.items():
        if type(attr) is not str or attr in _TRANSPORT_HANDLER_FORBIDDEN_ATTRS:
            return False
    return True


def _is_unmodified_stock_transport_handler(handler: Any, scheme: str) -> bool:
    if urllib.request.AbstractHTTPHandler.do_open is not _ORIG_ABSTRACT_DO_OPEN:
        return False
    if scheme == "http":
        return (
            type(handler) is urllib.request.HTTPHandler
            and urllib.request.HTTPHandler.http_open is _ORIG_HTTP_HANDLER_OPEN
            and _handler_vars_lack_transport_overrides(handler)
        )
    if scheme == "https" and _HTTPS_HANDLER_CLS is not None:
        return (
            type(handler) is _HTTPS_HANDLER_CLS
            and getattr(_HTTPS_HANDLER_CLS, "https_open", None) is _ORIG_HTTPS_HANDLER_OPEN
            and _handler_vars_lack_transport_overrides(handler)
        )
    return False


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


@dataclass(slots=True)
class _StockPreconnectState:
    """Request-scoped pre-connect evidence captured solely from a cloned stock HTTP/HTTPS handler."""

    do_open_calls: int = 0
    connect_entered: int = 0
    connected: bool = False
    bytes_sent: bool = False
    foreign_request_seen: bool = False
    wire_request_replayable: bool = False
    preconnect_reason: BaseException | None = None


def _find_opener_attempt_tracker(opener: Any) -> _AttemptBoundaryTracker | None:
    for handler in getattr(opener, "handlers", ()):
        if type(handler) is _AttemptBoundaryTracker:
            return handler
    return None


def _find_winning_stock_transport_handler(opener: Any, scheme: str) -> Any | None:
    if scheme not in ("http", "https"):
        return None
    handle_open_map = getattr(opener, "handle_open", None)
    if type(handle_open_map) is not dict or handle_open_map.get("default"):
        return None
    for handler in handle_open_map.get(scheme, ()):
        if type(handler) is urllib.request.ProxyHandler and getattr(handler, "_hermes_stock_proxy", False):
            continue
        if _is_unmodified_stock_transport_handler(handler, scheme):
            return handler
        return None
    return None


def _make_tracked_connection_class(http_class: type, state: _StockPreconnectState) -> type:
    def _tracked_preconnect_connect(self):
        state.connect_entered += 1
        try:
            result = super(_TrackedConnection, self).connect()
        except BaseException as connect_exc:
            if (
                state.connect_entered == 1
                and not state.connected
                and not state.bytes_sent
                and getattr(self, "sock", None) is None
            ):
                state.preconnect_reason = connect_exc
            raise
        state.connected = True
        return result

    def _tracked_preconnect_send(self, data):
        if getattr(self, "sock", None) is not None:
            state.bytes_sent = True
        try:
            return super(_TrackedConnection, self).send(data)
        finally:
            if getattr(self, "sock", None) is not None:
                state.bytes_sent = True

    class _TrackedConnection(http_class):  # type: ignore[valid-type,misc]
        connect = _tracked_preconnect_connect
        send = _tracked_preconnect_send

    return _TrackedConnection


def _run_tracked_open_attempt(
    opener: Any,
    request: urllib.request.Request,
    timeout: Any,
    tracker: _AttemptBoundaryTracker | None,
    stock_handler: Any | None,
    state: _StockPreconnectState,
):
    if stock_handler is None or tracker is None:
        return opener.open(request, timeout=timeout)

    def _tracked_do_open(http_class, req, **http_conn_args):
        state.do_open_calls += 1
        if (
            state.do_open_calls != 1
            or not _is_stock_http_connection_class(http_class)
            or not tracker.matches_active_wire_request(req)
        ):
            state.foreign_request_seen = True
            return _ORIG_ABSTRACT_DO_OPEN(stock_handler, http_class, req, **http_conn_args)
        state.wire_request_replayable = _is_replayable_request(req)
        tracked_cls = _make_tracked_connection_class(http_class, state)
        return _ORIG_ABSTRACT_DO_OPEN(stock_handler, tracked_cls, req, **http_conn_args)

    stock_handler.do_open = _tracked_do_open
    try:
        return opener.open(request, timeout=timeout)
    finally:
        vars(stock_handler).pop("do_open", None)


def _on_running_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


_TYPE_RAW_MRO_GET = vars(type)["__mro__"].__get__
_HERMES_REDIRECT_HANDLER_CLASSES: tuple[type, ...] = (
    SafeCredentialRedirectHandler,
    _TlsOrLoopbackRedirectHandler,
)
_HERMES_REDIRECT_HANDLER_TYPE_IDS: frozenset[int] = frozenset(
    id(cls) for cls in _HERMES_REDIRECT_HANDLER_CLASSES
)


def _verified_stock_preconnect_failure(
    opener: Any,
    tracker: _AttemptBoundaryTracker | None,
    state: _StockPreconnectState,
    exc: urllib.error.URLError,
) -> bool:
    if tracker is None or tracker.passed_preconnect_boundary():
        return False
    for handler in getattr(opener, "handlers", ()):
        if id(type(handler)) in _HERMES_REDIRECT_HANDLER_TYPE_IDS and handler._redirect_seen:
            return False
    try:
        reason = exc.reason
    except Exception:  # health: allow BLE001 -- fail closed if custom URLError reason descriptor raises
        return False
    return (
        reason is not None
        and reason is state.preconnect_reason
        and state.do_open_calls == 1
        and state.connect_entered == 1
        and not state.connected
        and not state.bytes_sent
        and not state.foreign_request_seen
    )


def _normalize_dns_host(host: Any) -> str:
    if type(host) is not str:
        return ""
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned.lower().rstrip(".")


def _is_timeout_error_instance(obj: Any) -> bool:
    try:
        return any(base is TimeoutError for base in _TYPE_RAW_MRO_GET(type(obj)))
    except Exception:  # health: allow BLE001 -- non-standard exception metaclasses fail closed
        return False


def _is_pre_connect_dns_timeout_for_host(exc: urllib.error.URLError, expected_host: str) -> bool:
    if not expected_host:
        return False
    try:
        reason = exc.reason
        if not _is_timeout_error_instance(reason):
            return False
        tagged_host = getattr(reason, "_hermes_dns_host", None)
        if tagged_host is not None:
            timed_out_host = _normalize_dns_host(tagged_host)
        else:
            msg = str(reason)
            if not msg.startswith(_DNS_TIMEOUT_MSG_PREFIX):
                return False
            timed_out_host = _normalize_dns_host(msg[len(_DNS_TIMEOUT_MSG_PREFIX):])
    except Exception:  # health: allow BLE001 -- custom TimeoutError descriptors fail closed without masking URLError
        return False
    return bool(timed_out_host) and timed_out_host == expected_host


def _is_replayable_request(request: urllib.request.Request) -> bool:
    live_vars = _resolve_live_request_dict(request)
    return live_vars is not None and _extract_passive_replayable_url(live_vars) is not None


def _clear_host_dns_timeout_negative_cache(host: str) -> None:
    bootstrap_mod = sys.modules.get("hermes_bootstrap")
    clear_fn = getattr(bootstrap_mod, "clear_dns_timeout_negative_cache", None)
    if callable(clear_fn):
        clear_fn(host)


_REQ_SELF_SENTINEL = object()
_REQ_VARS_SENTINEL = object()
_REQ_SELF_SENTINEL_ID = id(_REQ_SELF_SENTINEL)
_REQ_VARS_SENTINEL_ID = id(_REQ_VARS_SENTINEL)
_REQUEST_BASICSIZE = urllib.request.Request.__basicsize__
_REQUEST_RAW_DICT_DESCR = vars(urllib.request.Request)["__dict__"]
_REQUEST_RAW_DICT_GET = _REQUEST_RAW_DICT_DESCR.__get__
_SIMPLENAMESPACE_RAW_DICT_GET = vars(types.SimpleNamespace)["__dict__"].__get__
_PINNED_SUPPORTED_TYPES: tuple[type, ...] = (
    type(None),
    bool,
    int,
    float,
    complex,
    str,
    bytes,
    range,
    bytearray,
    array.array,
    memoryview,
    dict,
    list,
    tuple,
    frozenset,
    types.SimpleNamespace,
)
_ATOMIC_IMMUTABLE_TYPE_IDS: frozenset[int] = frozenset(
    id(cls) for cls in (type(None), bool, int, float, complex, str, bytes, range)
)
_REPLAYABLE_DATA_EXACT_TYPE_IDS: frozenset[int] = frozenset(
    id(cls) for cls in (type(None), bytes, bytearray, memoryview)
)
_NUMERIC_TIMEOUT_TYPE_IDS: frozenset[int] = frozenset({id(int), id(float)})
_ITERABLE_CONTAINER_TYPE_IDS: frozenset[int] = frozenset(id(cls) for cls in (list, tuple, frozenset))
_SEQUENCE_EXACT_TYPE_IDS: frozenset[int] = frozenset({id(list), id(tuple)})
_IMMUTABLE_COLLECTION_TYPE_IDS: frozenset[int] = frozenset({id(tuple), id(frozenset)})
_BUFFER_LEAF_EXACT_TYPE_IDS: frozenset[int] = frozenset({id(bytearray), id(array.array)})
_MEMORYVIEW_BACKING_EXACT_TYPE_IDS: frozenset[int] = frozenset(
    id(cls) for cls in (bytes, bytearray, array.array)
)
_WATCHED_REQUEST_KEYS: frozenset[str] = frozenset({"_data", "_full_url", "fragment", "method"})
_ORIG_STDLIB_REQUEST_ITEMS: tuple[tuple[str, Any], ...] = tuple(vars(urllib.request.Request).items())
_ORIG_STDLIB_REQUEST_BY_KEY: dict[str, Any] = dict(_ORIG_STDLIB_REQUEST_ITEMS)
_RequestClassItems = tuple[tuple[Any, Any], ...]
_RECONSTRUCTED_GRAPH_TYPE_IDS: frozenset[int] = frozenset(
    id(cls) for cls in (dict, list, bytearray, array.array, memoryview, types.SimpleNamespace)
)
_GC_ATOMIC_OR_CODE_TYPE_IDS: frozenset[int] = _ATOMIC_IMMUTABLE_TYPE_IDS | frozenset({id(types.CodeType)})
_HERMES_INTERNAL_HANDLER_CLASSES: tuple[type, ...] = (
    _AttemptBoundaryTracker,
    _CrossOriginRequestSanitizer,
)
_HERMES_INTERNAL_HANDLER_TYPE_IDS: frozenset[int] = frozenset(id(cls) for cls in _HERMES_INTERNAL_HANDLER_CLASSES)
_GC_SKIP_TRAVERSE_TYPE_IDS: frozenset[int] = _HERMES_INTERNAL_HANDLER_TYPE_IDS | frozenset(
    id(cls)
    for cls in (
        types.ModuleType,
        types.FrameType,
        types.GetSetDescriptorType,
        types.MemberDescriptorType,
        types.WrapperDescriptorType,
        types.MethodDescriptorType,
        getattr(types, "ClassMethodDescriptorType", None),
    )
    if cls is not None
)
_WATCHED_EXTERNAL_CLASSES: tuple[type, ...] = tuple(
    cls
    for cls in (
        urllib.request.Request,
        urllib.request.BaseHandler,
        urllib.request.OpenerDirector,
        urllib.request.AbstractHTTPHandler,
        urllib.request.HTTPHandler,
        _HTTPS_HANDLER_CLS,
        urllib.request.ProxyHandler,
        urllib.request.HTTPRedirectHandler,
        getattr(urllib.request, "UnknownHandler", None),
        getattr(urllib.request, "HTTPDefaultErrorHandler", None),
        getattr(urllib.request, "FTPHandler", None),
        getattr(urllib.request, "FileHandler", None),
        getattr(urllib.request, "DataHandler", None),
        getattr(urllib.request, "HTTPErrorProcessor", None),
        *_HERMES_INTERNAL_HANDLER_CLASSES,
        *_HERMES_REDIRECT_HANDLER_CLASSES,
        *_STOCK_HTTP_CONNECTION_CLASSES,
    )
    if type(cls) is type
)
_STDLIB_SKIP_CLASS_IDS: frozenset[int] = (
    frozenset({id(object), id(type)})
    | frozenset(id(cls) for cls in _WATCHED_EXTERNAL_CLASSES)
    | frozenset(id(cls) for cls in _PINNED_SUPPORTED_TYPES)
)
_STDLIB_FUNCTION_MODULES: frozenset[str] = frozenset(
    {
        "urllib.request",
        "urllib.parse",
        "urllib.error",
        "urllib.response",
        "http.client",
        "email.parser",
        "socket",
        "ssl",
        "agent.proxy_bypass",
        "agent.ssl_verify",
        __name__,
    }
)


@dataclass(frozen=True, slots=True)
class _RequestAttemptSnapshot:
    """Pristine pre-Attempt-1 Request object-graph snapshot restored before DNS retry."""

    can_restore: bool
    target_vars: dict[str, Any] | None = None
    saved_vars: dict[str, Any] | None = None
    request_items_snapshot: _RequestClassItems = ()
    orig_graph_ids: frozenset[int] = frozenset()
    orig_graph_refs: tuple[Any, ...] = ()
    orig_holder_ids: frozenset[int] = frozenset()


def _stdlib_request_entry_is_benign_extra(key: str, val: Any) -> bool:
    if key in ("__annotations__", "__annotations_cache__"):
        return type(val) is dict and len(val) == 0
    if key == "__annotate_func__":
        return val is None
    return False


def _stdlib_request_items_match_baseline(cur_items: _RequestClassItems) -> bool:
    matched_orig = 0
    for cur_k, cur_v in cur_items:
        if type(cur_k) is not str:
            return False
        if cur_k in _ORIG_STDLIB_REQUEST_BY_KEY:
            exp_v = _ORIG_STDLIB_REQUEST_BY_KEY[cur_k]
            if cur_v is not exp_v and not (cur_k == "__annotate_func__" and cur_v is None):
                return False
            matched_orig += 1
        elif not _stdlib_request_entry_is_benign_extra(cur_k, cur_v):
            return False
    return matched_orig == len(_ORIG_STDLIB_REQUEST_BY_KEY)


def _exact_items_match(cur_items: _RequestClassItems, exp_items: _RequestClassItems) -> bool:
    if len(cur_items) != len(exp_items):
        return False
    for (cur_k, cur_v), (exp_k, exp_v) in zip(cur_items, exp_items):
        if cur_k is not exp_k or cur_v is not exp_v:
            return False
    return True


def _stdlib_request_class_is_unmodified(expected_items: _RequestClassItems | None = None) -> bool:
    req_cls = urllib.request.Request
    try:
        mro = req_cls.__mro__
        if not (
            type(req_cls) is type
            and len(mro) == 2
            and mro[0] is req_cls
            and mro[1] is object
            and req_cls.__basicsize__ == _REQUEST_BASICSIZE
            and req_cls.__itemsize__ == 0
            and req_cls.__hash__ is object.__hash__
            and req_cls.__eq__ is object.__eq__
        ):
            return False
        cur_items = tuple(vars(req_cls).items())
        if not _stdlib_request_items_match_baseline(cur_items):
            return False
        return expected_items is None or _exact_items_match(cur_items, expected_items)
    except Exception:  # health: allow BLE001 -- fail closed if stdlib Request class inspection raises
        return False


def _resolve_live_request_dict(request: urllib.request.Request) -> dict[str, Any] | None:
    if type(request) is not urllib.request.Request or not _stdlib_request_class_is_unmodified():
        return None
    try:
        live_vars = _REQUEST_RAW_DICT_GET(request)
        if type(live_vars) is not dict or vars(request) is not live_vars:
            return None
        return live_vars
    except Exception:  # health: allow BLE001 -- fail closed if raw instance dictionary inspection raises
        return None


def _extract_passive_replayable_signature_from_vars(
    live_vars: dict[str, Any],
) -> tuple[str, str] | None:
    watched: dict[str, Any] = {}
    has_method = False
    for key, val in live_vars.items():
        if type(key) is not str or key == "get_method":
            return None
        if key in _WATCHED_REQUEST_KEYS:
            watched[key] = val
            if key == "method":
                has_method = True
    raw_data = watched.get("_data", None)
    if id(type(raw_data)) not in _REPLAYABLE_DATA_EXACT_TYPE_IDS:
        return None
    raw_url = watched.get("_full_url")
    fragment = watched.get("fragment")
    if type(raw_url) is not str or (fragment is not None and type(fragment) is not str):
        return None
    if has_method:
        raw_method = watched["method"]
        if type(raw_method) is not str:
            return None
        effective_method = raw_method
    else:
        effective_method = "POST" if raw_data is not None else "GET"
    effective_url = f"{raw_url}#{fragment}" if fragment else raw_url
    return effective_url, effective_method


def _extract_passive_replayable_url(live_vars: dict[str, Any]) -> str | None:
    sig = _extract_passive_replayable_signature_from_vars(live_vars)
    return sig[0] if sig is not None else None


def _extract_passive_replayable_signature(
    request: urllib.request.Request,
) -> tuple[str, str] | None:
    live_vars = _resolve_live_request_dict(request)
    if live_vars is None:
        return None
    return _extract_passive_replayable_signature_from_vars(live_vars)


def _is_weakref_type(cls: type) -> bool:
    try:
        return any(base is weakref.ReferenceType for base in _TYPE_RAW_MRO_GET(cls))
    except Exception:  # health: allow BLE001 -- non-standard metaclasses fail closed to non-weakref
        return False


def _collect_code_global_names(root_code: types.CodeType) -> frozenset[str]:
    names: set[str] = set()
    pending = [root_code]
    while pending:
        code_obj = pending.pop()
        for name in code_obj.co_names:
            if type(name) is str:
                names.add(name)
        for const in code_obj.co_consts:
            if type(const) is types.CodeType:
                pending.append(const)
    return frozenset(names)


def _record_forbidden_obj(obj: Any, forbidden: set[int], held_refs: list[Any]) -> None:
    forbidden.add(id(obj))
    held_refs.append(obj)


def _enqueue_function_referents(
    fn: types.FunctionType,
    stack: list[Any],
    forbidden: set[int],
    held_refs: list[Any],
) -> None:
    g_dict = fn.__globals__
    b_dict = fn.__builtins__
    if type(g_dict) is dict:
        _record_forbidden_obj(g_dict, forbidden, held_refs)
    if type(b_dict) is dict:
        _record_forbidden_obj(b_dict, forbidden, held_refs)
    for ref in gc.get_referents(fn):
        if ref is not g_dict and ref is not b_dict:
            stack.append(ref)
    mod_name = fn.__module__
    code_obj = fn.__code__
    if (
        type(g_dict) is dict
        and type(code_obj) is types.CodeType
        and (type(mod_name) is not str or mod_name not in _STDLIB_FUNCTION_MODULES)
    ):
        co_names = _collect_code_global_names(code_obj)
        if co_names:
            for gk, gv in tuple(g_dict.items()):
                if type(gk) is str and gk in co_names:
                    stack.append(gv)


def _seed_external_roots(
    opener: Any,
    stack: list[Any],
    forbidden: set[int],
    held_refs: list[Any],
) -> None:
    for cls in _WATCHED_EXTERNAL_CLASSES:
        _record_forbidden_obj(cls, forbidden, held_refs)
        for _k, val in tuple(vars(cls).items()):
            stack.append(val)
    if opener is not None:
        stack.append(opener)
    installed = getattr(urllib.request, "_opener", None)
    if installed is not None and installed is not opener:
        stack.append(installed)


def _enqueue_non_function_referents(cur: Any, cur_type: type, stack: list[Any]) -> None:
    if cur_type is memoryview and cur.obj is not None:
        stack.append(cur.obj)
    elif _is_weakref_type(cur_type):
        target = weakref.ReferenceType.__call__(cur)
        if target is not None:
            stack.append(target)
    stack.extend(gc.get_referents(cur))


def _collect_forbidden_external_ids(
    opener: Any = None,
    *,
    request_bound_ids: frozenset[int] = frozenset(),
) -> tuple[frozenset[int], tuple[Any, ...]]:
    forbidden: set[int] = set()
    held_refs: list[Any] = []
    seen: set[int] = set()
    stack: list[Any] = []
    _seed_external_roots(opener, stack, forbidden, held_refs)
    while stack:
        cur = stack.pop()
        cid = id(cur)
        if cid in request_bound_ids:
            raise TypeError("external state pre-binds request")
        if cid in seen or cid in _STDLIB_SKIP_CLASS_IDS:
            continue
        cur_type = type(cur)
        if cur_type is int and cur >= 65536:
            forbidden.add(cur)
            continue
        ctid = id(cur_type)
        if ctid in _GC_ATOMIC_OR_CODE_TYPE_IDS or ctid in _GC_SKIP_TRAVERSE_TYPE_IDS:
            continue
        seen.add(cid)
        if ctid in _RECONSTRUCTED_GRAPH_TYPE_IDS:
            _record_forbidden_obj(cur, forbidden, held_refs)
        if cur_type is types.FunctionType:
            _enqueue_function_referents(cur, stack, forbidden, held_refs)
        else:
            _enqueue_non_function_referents(cur, cur_type, stack)
    return frozenset(forbidden), tuple(held_refs)


def _is_purely_atomic_immutable(obj: Any) -> bool:
    stack: list[tuple[Any, bool]] = [(obj, False)]
    in_progress: set[int] = set()
    completed: set[int] = set()
    while stack:
        cur, exiting = stack.pop()
        cid = id(cur)
        if exiting:
            in_progress.discard(cid)
            completed.add(cid)
            continue
        ctid = id(type(cur))
        if ctid in _ATOMIC_IMMUTABLE_TYPE_IDS or cid in completed:
            continue
        if ctid not in _IMMUTABLE_COLLECTION_TYPE_IDS or cid in in_progress:
            return False
        in_progress.add(cid)
        stack.append((cur, True))
        stack.extend((item, False) for item in cur)
    return True


def _record_graph_target_and_holder(
    node: Any,
    ids: set[int],
    refs: list[Any],
    holders: set[int],
) -> None:
    nid = id(node)
    holders.add(nid)
    if nid not in ids:
        ids.add(nid)
        refs.append(node)


def _collect_reconstructed_graph_nodes(
    request: urllib.request.Request,
    raw_vars: dict[str, Any],
) -> tuple[frozenset[int], tuple[Any, ...], frozenset[int]]:
    req_id, vars_id = id(request), id(raw_vars)
    ids: set[int] = {vars_id}
    refs: list[Any] = [raw_vars]
    holders: set[int] = {req_id, vars_id}
    seen: set[int] = {req_id, vars_id}
    stack: list[Any] = [item for pair in raw_vars.items() for item in pair]
    while stack:
        cur = stack.pop()
        cid = id(cur)
        if cid in seen:
            continue
        cur_type = type(cur)
        ctid = id(cur_type)
        if ctid in _ATOMIC_IMMUTABLE_TYPE_IDS:
            continue
        if ctid in _IMMUTABLE_COLLECTION_TYPE_IDS and _is_purely_atomic_immutable(cur):
            seen.add(cid)
            continue
        seen.add(cid)
        if ctid in _RECONSTRUCTED_GRAPH_TYPE_IDS or ctid in _IMMUTABLE_COLLECTION_TYPE_IDS:
            _record_graph_target_and_holder(cur, ids, refs, holders)
        if cur_type is dict:
            stack.extend(cur.keys())
            stack.extend(cur.values())
        elif ctid in _ITERABLE_CONTAINER_TYPE_IDS:
            stack.extend(cur)
        elif cur_type is memoryview:
            for mref in gc.get_referents(cur):
                if id(type(mref)) not in _ATOMIC_IMMUTABLE_TYPE_IDS:
                    _record_graph_target_and_holder(mref, ids, refs, holders)
            if cur.obj is not None:
                stack.append(cur.obj)
        elif cur_type is types.SimpleNamespace:
            ns_dict = _resolve_simplenamespace_dict(cur)
            if ns_dict is not None:
                _record_graph_target_and_holder(ns_dict, ids, refs, holders)
                stack.append(ns_dict)
    return frozenset(ids), tuple(refs), frozenset(holders)


def _dedup_object_refs(first: tuple[Any, ...], second: tuple[Any, ...]) -> tuple[Any, ...]:
    seen_ids: set[int] = set()
    merged: list[Any] = []
    for item in (*first, *second):
        iid = id(item)
        if iid not in seen_ids:
            seen_ids.add(iid)
            merged.append(item)
    return tuple(merged)


def _has_live_weakrefs(target: Any) -> bool:
    try:
        return bool(weakref.getweakrefs(target))
    except TypeError:
        return False


def _graph_has_external_referrers(
    targets_tuple: tuple[Any, ...],
    allowed_holder_ids: frozenset[int],
) -> bool:
    if not targets_tuple:
        return False
    for target in targets_tuple:
        if _has_live_weakrefs(target):
            return True
    permitted = set(allowed_holder_ids) | {id(targets_tuple)}
    for ref in gc.get_referrers(*targets_tuple):
        if type(ref) is not types.FrameType and id(ref) not in permitted:
            return True
    return False


def _resolve_simplenamespace_dict(obj: Any) -> dict[str, Any] | None:
    if type(obj) is not types.SimpleNamespace:
        return None
    raw_dict = _SIMPLENAMESPACE_RAW_DICT_GET(obj)
    return raw_dict if (type(raw_dict) is dict and vars(obj) is raw_dict) else None


def _preseed_graph_namespaces(
    obj: Any,
    memo: dict[int, Any],
    seen: set[int],
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    forbidden_ids: frozenset[int],
) -> None:
    obj_id = id(obj)
    if obj_id in seen or obj_id in memo:
        return
    obj_type = type(obj)
    obj_type_id = id(obj_type)
    if obj_type_id in _ATOMIC_IMMUTABLE_TYPE_IDS:
        return
    if obj_id in forbidden_ids:
        raise TypeError("request graph aliases external state")
    if obj_type_id in _BUFFER_LEAF_EXACT_TYPE_IDS:
        return
    if obj_type is dict:
        seen.add(obj_id)
        for key, val in obj.items():
            _preseed_graph_namespaces(key, memo, seen, pairs, forbidden_ids)
            _preseed_graph_namespaces(val, memo, seen, pairs, forbidden_ids)
        return
    if obj_type_id in _ITERABLE_CONTAINER_TYPE_IDS:
        seen.add(obj_id)
        for item in obj:
            _preseed_graph_namespaces(item, memo, seen, pairs, forbidden_ids)
        return
    if obj_type is memoryview:
        seen.add(obj_id)
        _preseed_graph_namespaces(obj.obj, memo, seen, pairs, forbidden_ids)
        return
    raw_dict = _resolve_simplenamespace_dict(obj)
    if raw_dict is None:
        return
    seen.add(obj_id)
    dict_id = id(raw_dict)
    if dict_id in memo or dict_id in forbidden_ids:
        raise TypeError("unsupported shared SimpleNamespace __dict__")
    cloned_ns = types.SimpleNamespace()
    cloned_dict = _SIMPLENAMESPACE_RAW_DICT_GET(cloned_ns)
    memo[obj_id] = cloned_ns
    memo[dict_id] = cloned_dict
    pairs.append((raw_dict, cloned_dict))
    if dict_id not in seen:
        seen.add(dict_id)
        for key, val in raw_dict.items():
            _preseed_graph_namespaces(key, memo, seen, pairs, forbidden_ids)
            _preseed_graph_namespaces(val, memo, seen, pairs, forbidden_ids)


def _cast_memoryview_layout(
    base: memoryview,
    fmt: str,
    shape: tuple[int, ...],
    ndim: int,
    raw_len: int,
) -> memoryview:
    if base.format == fmt and base.shape == shape and base.ndim == ndim:
        return base
    byte_view = base if (base.format == "B" and base.ndim == 1) else base.cast("B")
    if ndim == 0:
        return byte_view.cast(fmt, ())
    if ndim != 1 or fmt != "B" or shape != (raw_len,):
        return byte_view.cast(fmt, shape)
    return byte_view


@dataclass(slots=True)
class _GraphCloneContext:
    memo: dict[int, Any]
    in_progress: set[int]
    forbidden_ids: frozenset[int]


@dataclass(slots=True)
class _GraphVerifyContext:
    memo: dict[int, Any]
    sentinel_map: dict[int, Any]
    fwd: dict[int, int]
    rev: dict[int, int]


def _clone_memoryview_node(mv: memoryview, ctx: _GraphCloneContext) -> memoryview:
    if not mv.c_contiguous:
        raise ValueError("non-contiguous memoryview")
    backing_obj = mv.obj
    if backing_obj is None or id(type(backing_obj)) not in _MEMORYVIEW_BACKING_EXACT_TYPE_IDS:
        raise ValueError("unsupported memoryview backing")
    raw = mv.tobytes()
    orig_view = memoryview(backing_obj)
    if (orig_view.readonly and not mv.readonly) or orig_view.nbytes != len(raw) or orig_view.tobytes() != raw:
        raise ValueError("sliced memoryview")
    copied_obj = _clone_graph_node(backing_obj, ctx)
    cand = _cast_memoryview_layout(memoryview(copied_obj), mv.format, tuple(mv.shape), mv.ndim, len(raw))
    rebuilt = cand.toreadonly() if (mv.readonly and not cand.readonly) else cand
    if not (
        rebuilt.format == mv.format
        and rebuilt.shape == mv.shape
        and rebuilt.strides == mv.strides
        and rebuilt.ndim == mv.ndim
        and rebuilt.readonly == mv.readonly
        and rebuilt.itemsize == mv.itemsize
        and rebuilt.tobytes() == raw
    ):
        raise ValueError("memoryview layout mismatch")
    ctx.memo[id(mv)] = rebuilt
    return rebuilt


def _clone_bytearray_node(obj: bytearray, ctx: _GraphCloneContext) -> bytearray:
    cloned = bytearray(obj)
    ctx.memo[id(obj)] = cloned
    return cloned


def _clone_array_node(obj: array.array, ctx: _GraphCloneContext) -> array.array:
    cloned = array.array(obj.typecode, obj)
    ctx.memo[id(obj)] = cloned
    return cloned


def _clone_dict_node(obj: dict[Any, Any], ctx: _GraphCloneContext) -> dict[Any, Any]:
    cloned: dict[Any, Any] = {}
    ctx.memo[id(obj)] = cloned
    for key, val in obj.items():
        cloned[_clone_graph_node(key, ctx)] = _clone_graph_node(val, ctx)
    return cloned


def _clone_list_node(obj: list[Any], ctx: _GraphCloneContext) -> list[Any]:
    cloned: list[Any] = []
    ctx.memo[id(obj)] = cloned
    cloned.extend(_clone_graph_node(item, ctx) for item in obj)
    return cloned


def _clone_tuple_node(obj: tuple[Any, ...], ctx: _GraphCloneContext) -> tuple[Any, ...]:
    obj_id = id(obj)
    if obj_id in ctx.in_progress:
        raise ValueError("cyclic tuple in request graph")
    ctx.in_progress.add(obj_id)
    try:
        orig_items = list(obj)
        elems = [_clone_graph_node(item, ctx) for item in orig_items]
    finally:
        ctx.in_progress.discard(obj_id)
    cloned = obj if all(c is o for c, o in zip(elems, orig_items)) else tuple(elems)
    ctx.memo[obj_id] = cloned
    return cloned


def _clone_frozenset_node(obj: frozenset[Any], ctx: _GraphCloneContext) -> frozenset[Any]:
    obj_id = id(obj)
    if obj_id in ctx.in_progress:
        raise ValueError("cyclic frozenset in request graph")
    ctx.in_progress.add(obj_id)
    try:
        orig_items = list(obj)
        elems = [_clone_graph_node(item, ctx) for item in orig_items]
    finally:
        ctx.in_progress.discard(obj_id)
    if not all(c is o for c, o in zip(elems, orig_items)):
        raise TypeError("unsupported rebuilt frozenset in request graph")
    ctx.memo[obj_id] = obj
    return obj


_EXACT_TYPE_CLONERS_BY_ID: dict[int, Callable[[Any, _GraphCloneContext], Any]] = {
    id(bytearray): _clone_bytearray_node,
    id(array.array): _clone_array_node,
    id(memoryview): _clone_memoryview_node,
    id(dict): _clone_dict_node,
    id(list): _clone_list_node,
    id(tuple): _clone_tuple_node,
    id(frozenset): _clone_frozenset_node,
}


def _clone_graph_node(obj: Any, ctx: _GraphCloneContext) -> Any:
    obj_id = id(obj)
    if obj_id in ctx.memo:
        return ctx.memo[obj_id]
    obj_type_id = id(type(obj))
    if obj_type_id in _ATOMIC_IMMUTABLE_TYPE_IDS:
        return obj
    if obj_id in ctx.forbidden_ids:
        raise TypeError("request graph aliases external state")
    cloner = _EXACT_TYPE_CLONERS_BY_ID.get(obj_type_id)
    if cloner is not None:
        return cloner(obj, ctx)
    raise TypeError("unsupported request graph type")


def _verify_buffer_leaf_pair(orig: Any, clone: Any) -> None:
    if type(orig) is array.array:
        if (orig.typecode, orig.tobytes()) != (clone.typecode, clone.tobytes()):
            raise ValueError("array content mismatch")
    elif orig != clone:
        raise ValueError("bytearray content mismatch")


def _verify_pair_children(orig: Any, clone: Any, ctx: _GraphVerifyContext) -> None:
    obj_type = type(orig)
    obj_type_id = id(obj_type)
    if obj_type is dict:
        if len(orig) != len(clone):
            raise ValueError("dict length mismatch")
        for (ok, ov), (ck, cv) in zip(orig.items(), clone.items()):
            _verify_cloned_pair(ok, ck, ctx)
            _verify_cloned_pair(ov, cv, ctx)
        return
    if obj_type_id in _SEQUENCE_EXACT_TYPE_IDS:
        if len(orig) != len(clone):
            raise ValueError("sequence length mismatch")
        for oi, ci in zip(orig, clone):
            _verify_cloned_pair(oi, ci, ctx)
        return
    if obj_type is frozenset:
        if orig is not clone:
            raise ValueError("frozenset identity mismatch")
        for oi in orig:
            _verify_cloned_pair(oi, oi, ctx)
        return
    if obj_type is memoryview:
        if (orig.format, orig.shape, orig.readonly, orig.tobytes()) != (
            clone.format,
            clone.shape,
            clone.readonly,
            clone.tobytes(),
        ):
            raise ValueError("memoryview bijection mismatch")
        _verify_cloned_pair(orig.obj, clone.obj, ctx)
        return
    if obj_type_id in _BUFFER_LEAF_EXACT_TYPE_IDS:
        _verify_buffer_leaf_pair(orig, clone)
        return
    orig_dict = _resolve_simplenamespace_dict(orig)
    clone_dict = _resolve_simplenamespace_dict(clone)
    if orig_dict is None or clone_dict is None:
        raise ValueError("unexpected instance in cloned graph")
    _verify_cloned_pair(orig_dict, clone_dict, ctx)


def _verify_cloned_pair(orig: Any, clone: Any, ctx: _GraphVerifyContext) -> None:
    orig_id, clone_id = id(orig), id(clone)
    if orig_id in ctx.sentinel_map:
        if clone is not ctx.sentinel_map[orig_id] or ctx.rev.get(clone_id, orig_id) != orig_id:
            raise ValueError("sentinel bijection mismatch")
        ctx.fwd[orig_id] = clone_id
        ctx.rev[clone_id] = orig_id
        return
    if clone_id in ctx.rev and ctx.rev[clone_id] != orig_id:
        raise ValueError("reverse bijection collision")
    orig_type = type(orig)
    if orig_type is not type(clone):
        raise ValueError("cloned type mismatch")
    orig_type_id = id(orig_type)
    if orig_type_id in _ATOMIC_IMMUTABLE_TYPE_IDS:
        if orig is not clone:
            raise ValueError("atomic identity mismatch")
        return
    if orig_id in ctx.fwd:
        if ctx.fwd[orig_id] != clone_id:
            raise ValueError("forward bijection mismatch")
        return
    if orig_type_id not in _IMMUTABLE_COLLECTION_TYPE_IDS and orig is clone:
        raise ValueError("mutable node shared across snapshot boundary")
    ctx.fwd[orig_id] = clone_id
    ctx.rev[clone_id] = orig_id
    _verify_pair_children(orig, clone, ctx)


def _clone_request_vars_graph(
    raw_vars: dict[str, Any],
    memo_seed: dict[int, Any],
    forbidden_ids: frozenset[int],
) -> dict[str, Any]:
    clone_ctx = _GraphCloneContext(memo=dict(memo_seed), in_progress=set(), forbidden_ids=forbidden_ids)
    seen: set[int] = set()
    ns_dict_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for key, val in raw_vars.items():
        _preseed_graph_namespaces(key, clone_ctx.memo, seen, ns_dict_pairs, forbidden_ids)
        _preseed_graph_namespaces(val, clone_ctx.memo, seen, ns_dict_pairs, forbidden_ids)
    for orig_dict, cloned_dict in ns_dict_pairs:
        for key, val in orig_dict.items():
            cloned_dict[_clone_graph_node(key, clone_ctx)] = _clone_graph_node(val, clone_ctx)
    cloned_root = {_clone_graph_node(k, clone_ctx): _clone_graph_node(v, clone_ctx) for k, v in raw_vars.items()}
    if len(cloned_root) != len(raw_vars):
        raise ValueError("root attribute count mismatch")
    verify_ctx = _GraphVerifyContext(memo=clone_ctx.memo, sentinel_map=memo_seed, fwd={}, rev={})
    for (ok, ov), (ck, cv) in zip(raw_vars.items(), cloned_root.items()):
        _verify_cloned_pair(ok, ck, verify_ctx)
        _verify_cloned_pair(ov, cv, verify_ctx)
    return cloned_root


def _capture_request_attempt_snapshot(
    request: urllib.request.Request,
    live_vars: dict[str, Any] | None = None,
    *,
    opener: Any = None,
) -> _RequestAttemptSnapshot:
    resolved_vars = _resolve_live_request_dict(request) if live_vars is None else live_vars
    if resolved_vars is None or _extract_passive_replayable_url(resolved_vars) is None:
        return _RequestAttemptSnapshot(can_restore=False)
    try:
        req_items = tuple(vars(urllib.request.Request).items())
        bound_ids = frozenset({id(request), id(resolved_vars)})
        forbidden_ids, held_refs = _collect_forbidden_external_ids(opener, request_bound_ids=bound_ids)
        memo_seed = {id(request): _REQ_SELF_SENTINEL, id(resolved_vars): _REQ_VARS_SENTINEL}
        cloned_vars = _clone_request_vars_graph(resolved_vars, memo_seed, forbidden_ids)
        del held_refs
        orig_ids, orig_refs, orig_holders = _collect_reconstructed_graph_nodes(request, resolved_vars)
        if _graph_has_external_referrers(orig_refs, orig_holders | frozenset({id(orig_refs)})):
            return _RequestAttemptSnapshot(can_restore=False)
    except Exception:  # health: allow BLE001 -- custom Request attributes fail closed when graph is outside supported algebra
        return _RequestAttemptSnapshot(can_restore=False)
    return _RequestAttemptSnapshot(
        can_restore=True,
        target_vars=resolved_vars,
        saved_vars=cloned_vars,
        request_items_snapshot=req_items,
        orig_graph_ids=orig_ids,
        orig_graph_refs=orig_refs,
        orig_holder_ids=orig_holders,
    )


def _can_commit_restored_request_vars(
    request: urllib.request.Request,
    snapshot: _RequestAttemptSnapshot | None,
    target_vars: dict[str, Any],
) -> bool:
    return (
        snapshot is not None
        and snapshot.can_restore
        and type(request) is urllib.request.Request
        and _stdlib_request_class_is_unmodified(snapshot.request_items_snapshot)
        and _resolve_live_request_dict(request) is target_vars
    )


def _prepare_restored_request_vars(
    request: urllib.request.Request,
    snapshot: _RequestAttemptSnapshot | None,
    *,
    opener: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    if (
        snapshot is None
        or snapshot.target_vars is None
        or snapshot.saved_vars is None
        or not _can_commit_restored_request_vars(request, snapshot, snapshot.target_vars)
    ):
        return None
    live_vars = snapshot.target_vars
    try:
        post_forbidden, post_refs = _collect_forbidden_external_ids(opener)
        cur_ids, cur_refs, cur_holders = _collect_reconstructed_graph_nodes(request, live_vars)
        disjoint = (snapshot.orig_graph_ids | cur_ids).isdisjoint(post_forbidden)
        del post_refs
        if not disjoint:
            del cur_refs
            return None
        post_targets = _dedup_object_refs(snapshot.orig_graph_refs, cur_refs)
        del cur_refs
        post_allowed = (
            snapshot.orig_holder_ids
            | cur_holders
            | frozenset({id(snapshot), id(snapshot.orig_graph_refs), id(post_targets)})
        )
        has_ext = _graph_has_external_referrers(post_targets, post_allowed)
        del post_targets
        if has_ext:
            return None
        memo_seed = {_REQ_SELF_SENTINEL_ID: request, _REQ_VARS_SENTINEL_ID: live_vars}
        restored_vars = _clone_request_vars_graph(snapshot.saved_vars, memo_seed, frozenset())
    except Exception:  # health: allow BLE001 -- fail closed before backoff/mutation if second-pass graph reconstruction fails
        return None
    return live_vars, restored_vars


def _is_eligible_for_dns_retry(
    opener: Any,
    tracker: _AttemptBoundaryTracker | None,
    state: _StockPreconnectState,
    request: urllib.request.Request,
    exc: urllib.error.URLError,
    expected_host: str,
    *,
    request_snapshot: _RequestAttemptSnapshot | None,
) -> bool:
    if (
        request_snapshot is None
        or not request_snapshot.can_restore
        or not state.wire_request_replayable
        or not _is_replayable_request(request)
    ):
        return False
    if _on_running_event_loop():
        return False
    if not _verified_stock_preconnect_failure(opener, tracker, state, exc):
        return False
    return _is_pre_connect_dns_timeout_for_host(exc, expected_host)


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


def _classify_passive_retry_timeout(timeout: Any) -> tuple[bool, bool]:
    if id(type(timeout)) in _NUMERIC_TIMEOUT_TYPE_IDS:
        return (True, True) if timeout > 0 else (False, False)
    if timeout is None or timeout is getattr(socket, "_GLOBAL_DEFAULT_TIMEOUT", None):
        return (True, False)
    return (False, False)


def _resolve_retry_preconnect_context(
    opener: Any,
    request: urllib.request.Request,
    timeout: Any,
) -> tuple[_AttemptBoundaryTracker, Any, str, bool, float | None, _RequestAttemptSnapshot] | None:
    if type(request) is not urllib.request.Request:
        return None
    timeout_ok, has_numeric_timeout = _classify_passive_retry_timeout(timeout)
    if not timeout_ok:
        return None
    live_vars = _resolve_live_request_dict(request)
    passive_url = _extract_passive_replayable_url(live_vars) if live_vars is not None else None
    if passive_url is None:
        return None
    try:
        scheme, expected_host, _port = url_origin(passive_url)
    except ValueError:
        return None
    tracker = _find_opener_attempt_tracker(opener)
    stock_handler = _find_winning_stock_transport_handler(opener, scheme)
    if not expected_host or tracker is None or stock_handler is None or _on_running_event_loop():
        return None
    snapshot = _capture_request_attempt_snapshot(request, live_vars, opener=opener)
    if not snapshot.can_restore:
        return None
    deadline = (_urllib_clock() + float(timeout)) if has_numeric_timeout else None
    return tracker, stock_handler, expected_host, has_numeric_timeout, deadline, snapshot


def _open_with(opener, request: urllib.request.Request, timeout: float):
    """Open ``request`` with a cloned opener, carrying its ``addheaders`` on the first hop only."""
    for name, value in getattr(opener, "_hermes_initial_addheaders", ()):
        if not request.has_header(name):
            request.add_header(name, value)
    retry_ctx = _resolve_retry_preconnect_context(opener, request, timeout)
    if retry_ctx is None:
        return opener.open(request, timeout=timeout)

    tracker, stock_handler, expected_host, has_numeric_timeout, deadline, request_snapshot = retry_ctx
    attempt = 0
    current_timeout = timeout
    try:
        while True:
            tracker.arm_attempt(request)
            state = _StockPreconnectState()
            try:
                return _run_tracked_open_attempt(
                    opener,
                    request,
                    current_timeout,
                    tracker,
                    stock_handler,
                    state,
                )
            except urllib.error.HTTPError:
                raise
            except urllib.error.URLError as exc:
                eligible = attempt < _DNS_TIMEOUT_RETRY_MAX_ATTEMPTS and _is_eligible_for_dns_retry(
                    opener,
                    tracker,
                    state,
                    request,
                    exc,
                    expected_host,
                    request_snapshot=request_snapshot,
                )
                state.preconnect_reason = None
                if not eligible:
                    raise
                prepared = _prepare_restored_request_vars(request, request_snapshot, opener=opener)
                if prepared is None:
                    raise
                target_vars, restored_vars = prepared
                budget_ok, retry_timeout = _compute_post_backoff_retry_timeout(deadline, timeout)
                if not budget_ok or not _can_commit_restored_request_vars(request, request_snapshot, target_vars):
                    raise
                target_vars.clear()
                target_vars.update(restored_vars)
                _clear_host_dns_timeout_negative_cache(expected_host)
                logger.warning(
                    "[URLLIB_DNS_RETRY] host=%s remaining_s=%.2f",
                    expected_host,
                    retry_timeout if has_numeric_timeout else -1.0,
                )
                attempt += 1
                current_timeout = retry_timeout
    finally:
        request_snapshot = None
        tracker.clear_attempt_references()


__all__ = [
    "SafeCredentialRedirectHandler",
    "open_credentialed_url",
    "open_tls_or_loopback_url",
    "require_tls_or_loopback",
    "url_origin",
]
