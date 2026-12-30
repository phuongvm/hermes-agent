"""Security policy for credential-bearing stdlib urllib requests."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import asyncio
import copy
import http.client
import logging
import socket
import ssl
import sys
import time
import types
from typing import Any, ClassVar
import urllib.error
import urllib.parse
import urllib.request

from agent.proxy_bypass import is_loopback_host

logger = logging.getLogger(__name__)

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
_BASE_HANDLER_RAW_DICT_GET = vars(urllib.request.BaseHandler)["__dict__"].__get__
_ORIG_PROXY_HANDLER_OPEN = urllib.request.ProxyHandler.proxy_open
_ORIG_PROXY_LAMBDA_CODE = vars(urllib.request.ProxyHandler({"http": "http://127.0.0.1"}))["http_open"].__code__
_TRANSPORT_HANDLER_FORBIDDEN_ATTRS = frozenset({
    "http_open", "https_open", "default_open", "do_open", "do_request_",
    "http_request", "https_request", "http_response", "https_response",
})
_STOCK_HTTP_CONNECTION_CLASSES: tuple[type, ...] = tuple(
    cls for cls in (http.client.HTTPConnection, getattr(http.client, "HTTPSConnection", None)) if isinstance(cls, type)
)
_STOCK_AUX_HANDLER_CLASSES: tuple[type, ...] = tuple(
    cls for name in ("UnknownHandler", "HTTPDefaultErrorHandler", "HTTPErrorProcessor", "FTPHandler", "FileHandler", "DataHandler")
    if type(cls := getattr(urllib.request, name, None)) is type
)
_ORIG_AUX_HANDLER_CLASS_ITEMS: dict[int, dict[str, Any]] = {
    id(cls): dict(vars(cls).items()) for cls in _STOCK_AUX_HANDLER_CLASSES
}
_STOCK_REQUEST_ALLOWED_KEYS: frozenset[str] = frozenset({
    "_full_url", "fragment", "type", "host", "port", "selector", "_data",
    "headers", "req_headers", "unredirected_hdrs", "_tunnel_host",
    "origin_req_host", "unverifiable", "method",
})
_NUMERIC_TIMEOUT_TYPE_IDS: frozenset[int] = frozenset({id(int), id(float)})
_REQUEST_BASICSIZE = urllib.request.Request.__basicsize__
_REQUEST_RAW_DICT_GET = vars(urllib.request.Request)["__dict__"].__get__
_ORIG_STDLIB_REQUEST_BY_KEY: dict[str, Any] = dict(vars(urllib.request.Request).items())
_TYPE_RAW_MRO_GET = vars(type)["__mro__"].__get__

_urllib_clock = time.monotonic
_urllib_sleep = time.sleep


def url_origin(url: str) -> tuple[str, str, int | None]:
    """Return a normalized (scheme, hostname, effective port) origin."""
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    port = parsed.port
    return scheme, (parsed.hostname or "").lower().rstrip("."), port if port is not None else _DEFAULT_PORTS.get(scheme)


def require_tls_or_loopback(url: str) -> str:
    """Return ``url`` if a credential may be sent to it, else raise ``ValueError``."""
    parsed = urllib.parse.urlsplit(url or "")
    scheme = parsed.scheme.lower()
    if scheme in ("https", "wss") or (scheme in ("http", "ws") and is_loopback_host(parsed.hostname)):
        return url
    raise ValueError(
        f"{scheme or '(no scheme)'}://{parsed.hostname or ''} must use https:// or wss:// "
        "(plaintext http:// and ws:// are accepted only for localhost)"
    )


def dials_loopback(url: str) -> bool:
    """True when ``url``'s host reaches loopback directly (``localhost[.]`` or exact loopback IP literal)."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in ("localhost", "localhost.") or is_loopback_host(host)


def _credential_scope(url: str) -> tuple[tuple[str, str, int | None], bool]:
    origin = url_origin(url)
    return origin, origin[0] == "http" and dials_loopback(url)


def _strip_headers(request, keep: frozenset[str]) -> None:
    for name, _value in list(request.header_items()):
        if name.lower() not in keep:
            request.remove_header(name)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so 3xx replies surface as ``HTTPError`` without repeating headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SafeCredentialRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Preserve request headers only while redirects stay on one origin reached the same way."""

    def __init__(self, original_url: str, *, cross_origin_safe_headers: Iterable[str] = _CROSS_ORIGIN_SAFE_HEADERS) -> None:
        self._original_scope = _credential_scope(original_url)
        self._cross_origin_safe_headers = frozenset(str(name).lower() for name in cross_origin_safe_headers)
        self._redirect_seen = False

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._redirect_seen = True
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _credential_scope(urllib.parse.urljoin(req.full_url, newurl)) != self._original_scope:
            _strip_headers(redirected, self._cross_origin_safe_headers)
        return redirected


class _TlsOrLoopbackRedirectHandler(SafeCredentialRedirectHandler):
    """Refuse a redirect hop that fails ``require_tls_or_loopback`` or leaves ``https://``."""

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

    handler_order: ClassVar[Any] = float("-inf")

    def __init__(self) -> None:
        self._armed = self._response_received = False
        self._bound_request: urllib.request.Request | None = None
        self._requests_started = 0

    def arm_attempt(self, request: urllib.request.Request) -> None:
        self._armed, self._bound_request, self._requests_started, self._response_received = True, request, 0, False

    def matches_active_wire_request(self, request: urllib.request.Request) -> bool:
        return self._armed and self._requests_started == 1 and not self._response_received and request is self._bound_request

    def clear_attempt_references(self) -> None:
        self._armed, self._bound_request = False, None

    def passed_preconnect_boundary(self) -> bool:
        return not self._armed or self._response_received or self._requests_started != 1

    def _on_request(self, request: urllib.request.Request):
        if self._armed:
            self._requests_started += 1
            if self._requests_started != 1 or request is not self._bound_request:
                self._bound_request = None
        return request

    def _on_response(self, _request: urllib.request.Request, response):
        if self._armed:
            self._response_received = True
        return response

    http_request = https_request = _on_request
    http_response = https_response = _on_response


class _CrossOriginRequestSanitizer(urllib.request.BaseHandler):
    """Strip headers after installed request processors have run."""

    handler_order: ClassVar[Any] = float("inf")

    def __init__(self, original_url: str) -> None:
        self._original_scope = _credential_scope(original_url)

    def _sanitize(self, request: urllib.request.Request):
        if _credential_scope(request.full_url) != self._original_scope:
            _strip_headers(request, _CROSS_ORIGIN_SAFE_HEADERS)
        return request

    http_request = https_request = _sanitize


_HERMES_REDIRECT_HANDLER_TYPE_IDS: frozenset[int] = frozenset(
    id(cls) for cls in (SafeCredentialRedirectHandler, _TlsOrLoopbackRedirectHandler)
)
_HANDLER_ALLOWED_VARS_BY_TYPE_ID: dict[int, frozenset[str]] = {
    id(urllib.request.HTTPHandler): frozenset({"_debuglevel", "parent"}),
    id(_AttemptBoundaryTracker): frozenset({"_armed", "_bound_request", "_requests_started", "_response_received", "parent"}),
    id(_CrossOriginRequestSanitizer): frozenset({"_original_scope", "parent"}),
    **({id(_HTTPS_HANDLER_CLS): frozenset({"_debuglevel", "_context", "_check_hostname", "parent"})} if _HTTPS_HANDLER_CLS is not None else {}),
    **{id(cls): frozenset({"parent"}) for cls in _STOCK_AUX_HANDLER_CLASSES},
    **{id(cls): frozenset({"_original_scope", "_cross_origin_safe_headers", "_redirect_seen", "parent"}) for cls in (SafeCredentialRedirectHandler, _TlsOrLoopbackRedirectHandler)},
}


def _resolved_https_context() -> ssl.SSLContext | None:
    from agent.ssl_verify import install_truststore

    install_truststore()
    return None


def _raw_handler_dict(handler: Any, allowed_keys: frozenset[str] | None = None) -> dict[str, Any] | None:
    try:
        inst_vars = _BASE_HANDLER_RAW_DICT_GET(handler)
        if type(inst_vars) is not dict or vars(handler) is not inst_vars:
            return None
    except Exception:  # health: allow BLE001 -- fail closed if raw handler dictionary inspection raises
        return None
    if allowed_keys is not None:
        for attr in inst_vars:
            if type(attr) is not str or attr in _TRANSPORT_HANDLER_FORBIDDEN_ATTRS or attr not in allowed_keys:
                return None
    return inst_vars


def _is_unmodified_stock_proxy_handler(handler: Any) -> bool:
    if type(handler) is not urllib.request.ProxyHandler or urllib.request.ProxyHandler.proxy_open is not _ORIG_PROXY_HANDLER_OPEN:
        return False
    inst_vars = _raw_handler_dict(handler)
    if inst_vars is None:
        return False
    for attr, fn in inst_vars.items():
        if type(attr) is not str:
            return False
        if attr == "proxies":
            if type(fn) is not dict:
                return False
        elif attr == "parent":
            if fn is not None and type(fn) is not urllib.request.OpenerDirector:
                return False
        else:
            if attr == "proxy_open" or not attr.endswith("_open"):
                return False
            if type(fn) is not types.FunctionType or fn.__code__ is not _ORIG_PROXY_LAMBDA_CODE or fn.__closure__ is not None or vars(fn):
                return False
            defaults = fn.__defaults__
            if type(defaults) is not tuple or len(defaults) != 3:
                return False
            proxy_url, proxy_type, bound_meth = defaults
            if not (
                type(proxy_url) is str and type(proxy_type) is str and proxy_type == attr[:-5]
                and type(bound_meth) is types.MethodType and bound_meth.__self__ is handler and bound_meth.__func__ is _ORIG_PROXY_HANDLER_OPEN
            ):
                return False
    return True


def _with_loopback_bypass(handler):
    is_stock_proxy = _is_unmodified_stock_proxy_handler(handler)
    cloned = copy.copy(handler)
    if isinstance(cloned, urllib.request.ProxyHandler) and hasattr(cloned, "http_open"):
        proxy_http_open = cloned.http_open
        cloned.http_open = lambda request: None if dials_loopback(request.full_url) else proxy_http_open(request)
    if is_stock_proxy:
        cloned._hermes_stock_proxy = True  # type: ignore[attr-defined]
    elif type(cloned) is urllib.request.ProxyHandler and (c_vars := _raw_handler_dict(cloned)) is not None:
        c_vars.pop("_hermes_stock_proxy", None)
    return cloned


def _is_unmodified_stock_transport_handler(handler: Any, scheme: str) -> bool:
    if urllib.request.AbstractHTTPHandler.do_open is not _ORIG_ABSTRACT_DO_OPEN:
        return False
    if scheme == "http":
        return (
            type(handler) is urllib.request.HTTPHandler
            and urllib.request.HTTPHandler.http_open is _ORIG_HTTP_HANDLER_OPEN
            and _raw_handler_dict(handler, _HANDLER_ALLOWED_VARS_BY_TYPE_ID[id(urllib.request.HTTPHandler)]) is not None
        )
    if scheme == "https" and _HTTPS_HANDLER_CLS is not None:
        return (
            type(handler) is _HTTPS_HANDLER_CLS
            and getattr(_HTTPS_HANDLER_CLS, "https_open", None) is _ORIG_HTTPS_HANDLER_OPEN
            and _raw_handler_dict(handler, _HANDLER_ALLOWED_VARS_BY_TYPE_ID[id(_HTTPS_HANDLER_CLS)]) is not None
        )
    return False


def _secure_opener_from_installed_policy(original_url: str, *, ssl_context=None, redirect_handler=None):
    """Clone the installed opener's handlers, replacing redirect policy only."""
    installed = getattr(urllib.request, "_opener", None)
    if installed is None:
        context = _resolved_https_context()
        installed = urllib.request.build_opener(*([] if context is None else [urllib.request.HTTPSHandler(context=context)]))

    _https_handler_cls = getattr(urllib.request, "HTTPSHandler", None)
    replace_https = ssl_context is not None and _https_handler_cls is not None
    handlers: list[Any] = [_AttemptBoundaryTracker()]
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
    handlers.append(_CrossOriginRequestSanitizer(original_url))
    secured = urllib.request.build_opener(*handlers)
    secured._hermes_initial_addheaders = list(getattr(installed, "addheaders", ()))
    secured.addheaders = []
    return secured


def open_credentialed_url(
    request: urllib.request.Request, *, timeout: float, opener_factory: Callable[..., Any] | None = None, ssl_context=None
):
    """Open a request without forwarding credentials across origins."""
    if opener_factory is None:
        return _open_with(_secure_opener_from_installed_policy(request.full_url, ssl_context=ssl_context), request, timeout)
    return opener_factory(SafeCredentialRedirectHandler(request.full_url)).open(request, timeout=timeout)


def open_credentialed_bytes(
    url: str, *, data: bytes | None = None, headers: Mapping[str, str] | Sequence[tuple[str, str]] = (),
    method: str | None = None, timeout: float, opener_factory: Callable[..., Any] | None = None, ssl_context=None,
):
    """Open a credentialed URL from immutable bytes/header primitives without caller Request mutation."""
    if type(url) is not str:
        raise TypeError(f"url must be str, got {type(url).__name__}")
    if method is not None and type(method) is not str:
        raise TypeError(f"method must be str or None, got {type(method).__name__}")
    if data is None or type(data) is bytes:
        body_bytes = data
    elif isinstance(data, memoryview):
        body_bytes = data.tobytes()
    elif isinstance(data, (bytes, bytearray)):
        body_bytes = bytes(data)
    else:
        raise TypeError(f"data must be bytes-like or None, got {type(data).__name__}")

    if isinstance(headers, Mapping):
        raw_pairs: Iterable[Any] = headers.items()
    elif isinstance(headers, Sequence) and not isinstance(headers, (str, bytes, bytearray)):
        raw_pairs = headers
    else:
        raise TypeError(f"headers must be Mapping or Sequence of (str, str), got {type(headers).__name__}")
    validated_pairs: list[tuple[str, str]] = []
    for pair in raw_pairs:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2 or type(pair[0]) is not str or type(pair[1]) is not str:
            raise TypeError("headers entries must be (str, str) pairs")
        validated_pairs.append((pair[0], pair[1]))

    request = urllib.request.Request(url, data=body_bytes, headers={}, method=method)
    for hk, hv in validated_pairs:
        request.add_header(hk, hv)
    return open_credentialed_url(request, timeout=timeout, opener_factory=opener_factory, ssl_context=ssl_context)


def open_tls_or_loopback_url(request: urllib.request.Request, *, timeout: float):
    """``open_credentialed_url`` for a request whose reply is stored as a credential."""
    try:
        require_tls_or_loopback(request.full_url)
    except ValueError as exc:
        raise urllib.error.URLError(str(exc)) from exc
    redirects = _TlsOrLoopbackRedirectHandler(request.full_url)
    return _open_with(_secure_opener_from_installed_policy(request.full_url, redirect_handler=redirects), request, timeout)


@dataclass(slots=True)
class _StockPreconnectState:
    do_open_calls: int = 0
    connect_entered: int = 0
    connected: bool = False
    bytes_sent: bool = False
    foreign_request_seen: bool = False
    preconnect_reason: BaseException | None = None


@dataclass(frozen=True, slots=True)
class _StockRequestSpec:
    full_url_with_fragment: str
    body_bytes: bytes | None
    headers_items: tuple[tuple[str, str], ...]
    unredirected_items: tuple[tuple[str, str], ...]
    initial_addheaders: tuple[tuple[str, str], ...]
    method: str | None
    origin_req_host: str
    unverifiable: bool

    def build_request(self) -> urllib.request.Request:
        req = urllib.request.Request(
            self.full_url_with_fragment, data=self.body_bytes, headers={},
            origin_req_host=self.origin_req_host, unverifiable=self.unverifiable, method=self.method,
        )
        req.headers, req.unredirected_hdrs = dict(self.headers_items), dict(self.unredirected_items)
        existing_lower = {k.lower() for k, _ in self.headers_items} | {k.lower() for k, _ in self.unredirected_items}
        for name, value in self.initial_addheaders:
            if name.lower() not in existing_lower:
                req.add_header(name, value)
                existing_lower.add(name.lower())
        return req


def _run_tracked_open_attempt(
    opener: Any, request: urllib.request.Request, timeout: Any,
    tracker: _AttemptBoundaryTracker, stock_handler: Any, state: _StockPreconnectState,
):
    _base_conn_cls: Any = None

    def _tracked_connect(conn_self):
        state.connect_entered += 1
        try:
            res = _base_conn_cls.connect(conn_self)
        except BaseException as connect_exc:
            if state.connect_entered == 1 and not state.connected and not state.bytes_sent and getattr(conn_self, "sock", None) is None:
                state.preconnect_reason = connect_exc
            raise
        state.connected = True
        return res

    def _tracked_send(conn_self, data):
        if getattr(conn_self, "sock", None) is not None:
            state.bytes_sent = True
        try:
            return _base_conn_cls.send(conn_self, data)
        finally:
            if getattr(conn_self, "sock", None) is not None:
                state.bytes_sent = True

    def _tracked_do_open(http_class, req, **http_conn_args):
        nonlocal _base_conn_cls
        state.do_open_calls += 1
        if state.do_open_calls != 1 or not any(http_class is c for c in _STOCK_HTTP_CONNECTION_CLASSES) or not tracker.matches_active_wire_request(req):
            state.foreign_request_seen = True
            return _ORIG_ABSTRACT_DO_OPEN(stock_handler, http_class, req, **http_conn_args)
        _base_conn_cls = http_class
        tracked_cls = type("_TrackedConnection", (http_class,), {"connect": _tracked_connect, "send": _tracked_send})
        return _ORIG_ABSTRACT_DO_OPEN(stock_handler, tracked_cls, req, **http_conn_args)

    stock_handler.do_open = _tracked_do_open
    try:
        return opener.open(request, timeout=timeout)
    finally:
        vars(stock_handler).pop("do_open", None)


def _on_running_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _normalize_dns_host(host: Any) -> str:
    if type(host) is not str:
        return ""
    cleaned = host.strip()
    return (cleaned[1:-1] if (cleaned.startswith("[") and cleaned.endswith("]")) else cleaned).lower().rstrip(".")


def _is_verified_preconnect_dns_timeout(
    opener: Any, tracker: _AttemptBoundaryTracker, state: _StockPreconnectState, exc: urllib.error.URLError, expected_host: str
) -> bool:
    if not expected_host or tracker.passed_preconnect_boundary():
        return False
    if any(id(type(h)) in _HERMES_REDIRECT_HANDLER_TYPE_IDS and h._redirect_seen for h in getattr(opener, "handlers", ())):
        return False
    try:
        reason = exc.reason
        if (
            reason is None or reason is not state.preconnect_reason
            or state.do_open_calls != 1 or state.connect_entered != 1
            or state.connected or state.bytes_sent or state.foreign_request_seen
            or not any(base is TimeoutError for base in _TYPE_RAW_MRO_GET(type(reason)))
        ):
            return False
        tagged_host = getattr(reason, "_hermes_dns_host", None)
        if tagged_host is not None:
            timed_out_host = _normalize_dns_host(tagged_host)
        else:
            msg = str(reason)
            if not msg.startswith(_DNS_TIMEOUT_MSG_PREFIX):
                return False
            timed_out_host = _normalize_dns_host(msg[len(_DNS_TIMEOUT_MSG_PREFIX):])
    except Exception:  # health: allow BLE001 -- custom descriptors fail closed
        return False
    return bool(timed_out_host) and timed_out_host == expected_host


def _class_items_match_baseline(cur_items: Iterable[tuple[Any, Any]], baseline: dict[str, Any]) -> bool:
    matched = 0
    for cur_k, cur_v in cur_items:
        if type(cur_k) is not str:
            return False
        if cur_k in baseline:
            if cur_v is not baseline[cur_k] and not (cur_k == "__annotate_func__" and cur_v is None):
                return False
            matched += 1
        elif cur_k in ("__annotations__", "__annotations_cache__"):
            if type(cur_v) is not dict or len(cur_v) != 0:
                return False
        elif cur_k == "__slotnames__":
            if type(cur_v) is not list or len(cur_v) != 0:
                return False
        elif not (cur_k == "__annotate_func__" and cur_v is None):
            return False
    return matched == len(baseline)


def _resolve_live_request_dict(request: urllib.request.Request) -> dict[str, Any] | None:
    req_cls = urllib.request.Request
    if type(request) is not req_cls:
        return None
    try:
        mro = req_cls.__mro__
        if not (
            type(req_cls) is type and len(mro) == 2 and mro[0] is req_cls and mro[1] is object
            and req_cls.__basicsize__ == _REQUEST_BASICSIZE and req_cls.__itemsize__ == 0
            and req_cls.__hash__ is object.__hash__ and req_cls.__eq__ is object.__eq__
            and _class_items_match_baseline(vars(req_cls).items(), _ORIG_STDLIB_REQUEST_BY_KEY)
        ):
            return None
        live_vars = _REQUEST_RAW_DICT_GET(request)
        return live_vars if (type(live_vars) is dict and vars(request) is live_vars) else None
    except Exception:  # health: allow BLE001 -- fail closed if Request inspection raises
        return None


def _is_stock_opener_handler(handler: Any) -> bool:
    h_cls = type(handler)
    h_tid = id(h_cls)
    if h_cls is urllib.request.HTTPHandler:
        return _is_unmodified_stock_transport_handler(handler, "http")
    if _HTTPS_HANDLER_CLS is not None and h_cls is _HTTPS_HANDLER_CLS:
        return _is_unmodified_stock_transport_handler(handler, "https")
    if h_cls is urllib.request.ProxyHandler:
        if urllib.request.ProxyHandler.proxy_open is not _ORIG_PROXY_HANDLER_OPEN:
            return False
        inst_vars = _raw_handler_dict(handler)
        if inst_vars is None or inst_vars.get("_hermes_stock_proxy") is not True:
            return False
        for attr, val in inst_vars.items():
            if type(attr) is not str:
                return False
            if attr == "_hermes_stock_proxy":
                continue
            if attr == "proxies":
                if type(val) is not dict:
                    return False
            elif attr == "parent":
                if val is not None and type(val) is not urllib.request.OpenerDirector:
                    return False
            elif not (attr.endswith("_open") and attr not in ("proxy_open", "default_open")):
                return False
        return True
    allowed_vars = _HANDLER_ALLOWED_VARS_BY_TYPE_ID.get(h_tid)
    if allowed_vars is None:
        return False
    if h_tid in _ORIG_AUX_HANDLER_CLASS_ITEMS:
        try:
            if not _class_items_match_baseline(vars(h_cls).items(), _ORIG_AUX_HANDLER_CLASS_ITEMS[h_tid]):
                return False
        except Exception:  # health: allow BLE001 -- fail closed
            return False
    inst_vars = _raw_handler_dict(handler, allowed_vars)
    if inst_vars is None:
        return False
    return inst_vars.get("_redirect_seen") is False if h_tid in _HERMES_REDIRECT_HANDLER_TYPE_IDS else True


def _is_stock_hermes_opener(opener: Any) -> tuple[tuple[str, str], ...] | None:
    if type(opener) is not urllib.request.OpenerDirector:
        return None
    addheaders = getattr(opener, "addheaders", None)
    raw_initial = getattr(opener, "_hermes_initial_addheaders", ())
    handlers = getattr(opener, "handlers", None)
    if type(addheaders) is not list or addheaders or (type(raw_initial) is not list and type(raw_initial) is not tuple):
        return None
    if type(handlers) is not list or not handlers:
        return None
    initial_pairs: list[tuple[str, str]] = []
    for item in raw_initial:
        if (type(item) is not tuple and type(item) is not list) or len(item) != 2:
            return None
        if type(item[0]) is not str or type(item[1]) is not str:
            return None
        initial_pairs.append((item[0], item[1]))
    return tuple(initial_pairs) if all(_is_stock_opener_handler(h) for h in handlers) else None


def _extract_stock_request_spec(
    request: urllib.request.Request, initial_addheaders: tuple[tuple[str, str], ...]
) -> _StockRequestSpec | None:
    inst_vars = _resolve_live_request_dict(request)
    if inst_vars is None or any(type(k) is not str or k not in _STOCK_REQUEST_ALLOWED_KEYS for k in inst_vars):
        return None

    raw_full_url, fragment = inst_vars.get("_full_url"), inst_vars.get("fragment")
    method, origin_req_host, unverifiable = inst_vars.get("method"), inst_vars.get("origin_req_host"), inst_vars.get("unverifiable")
    req_type, req_host, req_port, req_selector = inst_vars.get("type"), inst_vars.get("host"), inst_vars.get("port"), inst_vars.get("selector")
    raw_headers, raw_unredir = inst_vars.get("headers"), inst_vars.get("unredirected_hdrs")
    if (
        type(raw_full_url) is not str or not raw_full_url
        or (fragment is not None and type(fragment) is not str)
        or inst_vars.get("_tunnel_host") is not None
        or inst_vars.get("req_headers") is not None
        or (method is not None and type(method) is not str)
        or type(origin_req_host) is not str
        or type(unverifiable) is not bool
        or (req_type is not None and type(req_type) is not str)
        or (req_host is not None and type(req_host) is not str)
        or (req_port is not None and type(req_port) is not int)
        or (req_selector is not None and type(req_selector) is not str)
        or type(raw_headers) is not dict or any(type(k) is not str or type(v) is not str for k, v in raw_headers.items())
        or type(raw_unredir) is not dict or any(type(k) is not str or type(v) is not str for k, v in raw_unredir.items())
    ):
        return None

    raw_data = inst_vars.get("_data")
    data_cls = type(raw_data)
    if raw_data is None:
        body_bytes: bytes | None = None
    elif data_cls is bytes:
        body_bytes = raw_data
    elif data_cls is bytearray:
        body_bytes = bytes(raw_data)
    elif data_cls is memoryview:
        try:
            if raw_data.ndim > 1 or not raw_data.c_contiguous or (type(raw_data.obj) is not bytes and type(raw_data.obj) is not bytearray):
                return None
            body_bytes = raw_data.tobytes()
        except (BufferError, ValueError):
            return None
    else:
        return None

    full_url_with_fragment = f"{raw_full_url}#{fragment}" if fragment else raw_full_url
    try:
        probe = urllib.request.Request(
            full_url_with_fragment, data=body_bytes, headers={}, origin_req_host=origin_req_host, unverifiable=unverifiable, method=method
        )
    except Exception:  # health: allow BLE001 -- malformed URL fails closed
        return None
    if req_type is not None and (probe.type != req_type or probe.host != req_host or probe.selector != req_selector):
        return None

    return _StockRequestSpec(
        full_url_with_fragment, body_bytes, tuple(raw_headers.items()), tuple(raw_unredir.items()),
        initial_addheaders, method, origin_req_host, unverifiable,
    )


def _resolve_retry_preconnect_context(
    opener: Any, request: urllib.request.Request, timeout: Any
) -> tuple[_AttemptBoundaryTracker, Any, str, bool, float | None, _StockRequestSpec] | None:
    if type(request) is not urllib.request.Request or _on_running_event_loop():
        return None
    if id(type(timeout)) in _NUMERIC_TIMEOUT_TYPE_IDS:
        if not (timeout > 0):
            return None
        has_numeric_timeout = True
    elif timeout is None or timeout is getattr(socket, "_GLOBAL_DEFAULT_TIMEOUT", None):
        has_numeric_timeout = False
    else:
        return None
    if (initial_addheaders := _is_stock_hermes_opener(opener)) is None:
        return None
    if (spec := _extract_stock_request_spec(request, initial_addheaders)) is None:
        return None
    try:
        scheme, expected_host, _port = url_origin(spec.full_url_with_fragment)
    except ValueError:
        return None
    handle_open_map = getattr(opener, "handle_open", None)
    if scheme not in ("http", "https") or type(handle_open_map) is not dict or handle_open_map.get("default"):
        return None
    stock_handler = None
    for candidate in handle_open_map.get(scheme, ()):
        if type(candidate) is urllib.request.ProxyHandler and getattr(candidate, "_hermes_stock_proxy", False):
            continue
        stock_handler = candidate if _is_unmodified_stock_transport_handler(candidate, scheme) else None
        break
    tracker = next((h for h in getattr(opener, "handlers", ()) if type(h) is _AttemptBoundaryTracker), None)
    if not expected_host or tracker is None or stock_handler is None:
        return None
    deadline = (_urllib_clock() + float(timeout)) if has_numeric_timeout else None
    return tracker, stock_handler, expected_host, has_numeric_timeout, deadline, spec


def _open_with(opener, request: urllib.request.Request, timeout: float):
    """Open ``request`` with a cloned opener, carrying its ``addheaders`` on the first hop only."""
    retry_ctx = _resolve_retry_preconnect_context(opener, request, timeout)
    if retry_ctx is None:
        for name, value in getattr(opener, "_hermes_initial_addheaders", ()):
            if not request.has_header(name):
                request.add_header(name, value)
        return opener.open(request, timeout=timeout)

    tracker, stock_handler, expected_host, has_numeric_timeout, deadline, spec = retry_ctx
    attempt, current_timeout = 0, timeout
    try:
        while True:
            attempt_req = spec.build_request()
            tracker.arm_attempt(attempt_req)
            state = _StockPreconnectState()
            try:
                return _run_tracked_open_attempt(opener, attempt_req, current_timeout, tracker, stock_handler, state)
            except urllib.error.HTTPError:
                raise
            except urllib.error.URLError as exc:
                eligible = (
                    attempt < _DNS_TIMEOUT_RETRY_MAX_ATTEMPTS
                    and not _on_running_event_loop()
                    and _is_verified_preconnect_dns_timeout(opener, tracker, state, exc, expected_host)
                )
                state.preconnect_reason = None
                if not eligible or (deadline is not None and (deadline - _urllib_clock()) < (_DNS_TIMEOUT_RETRY_BACKOFF_S + _DNS_TIMEOUT_RETRY_MIN_REMAINING_S)):
                    raise
                _urllib_sleep(_DNS_TIMEOUT_RETRY_BACKOFF_S)
                if deadline is not None:
                    current_timeout = deadline - _urllib_clock()
                    if current_timeout < _DNS_TIMEOUT_RETRY_MIN_REMAINING_S:
                        raise
                if callable(clear_fn := getattr(sys.modules.get("hermes_bootstrap"), "clear_dns_timeout_negative_cache", None)):
                    clear_fn(expected_host)
                logger.warning("[URLLIB_DNS_RETRY] host=%s remaining_s=%.2f", expected_host, current_timeout if has_numeric_timeout else -1.0)
                attempt += 1
    finally:
        tracker.clear_attempt_references()


__all__ = [
    "SafeCredentialRedirectHandler", "open_credentialed_bytes", "open_credentialed_url",
    "open_tls_or_loopback_url", "require_tls_or_loopback", "url_origin",
]
