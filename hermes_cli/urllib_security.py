"""Security policy for credential-bearing stdlib urllib requests."""

from __future__ import annotations

from dataclasses import dataclass
import array
import asyncio
import copy
import http.client
import logging
import ssl
import sys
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
_HTTPS_HANDLER_CLS = getattr(urllib.request, "HTTPSHandler", None)
_ORIG_ABSTRACT_DO_OPEN = urllib.request.AbstractHTTPHandler.do_open
_ORIG_HTTP_HANDLER_OPEN = urllib.request.HTTPHandler.http_open
_ORIG_HTTPS_HANDLER_OPEN = getattr(_HTTPS_HANDLER_CLS, "https_open", None) if _HTTPS_HANDLER_CLS is not None else None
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
        self._expected_url = original_url
        self._expected_method = ""
        self._active_wire_request: urllib.request.Request | None = None
        self._requests_started = 0
        self._response_received = False

    def bind_attempt_request(self, request: urllib.request.Request) -> None:
        self._expected_url = request.full_url
        self._expected_method = request.get_method()
        self._active_wire_request = request
        self._requests_started = 0
        self._response_received = False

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
            and request is self._active_wire_request
            and request.full_url == self._expected_url
            and request.get_method() == self._expected_method
        )

    def clear_attempt_references(self) -> None:
        self._active_wire_request = None

    def passed_preconnect_boundary(self) -> bool:
        return self._response_received or self._requests_started != 1

    def _on_request(self, request: urllib.request.Request):
        self._requests_started += 1
        return request

    def _on_response(self, _request: urllib.request.Request, response):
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


def _is_unmodified_stock_proxy_handler(handler: Any) -> bool:
    if type(handler) is not urllib.request.ProxyHandler:
        return False
    inst_vars = vars(handler)
    if "proxy_open" in inst_vars:
        return False
    for attr, val in inst_vars.items():
        if attr == "proxies":
            continue
        if attr.endswith("_open"):
            qualname = getattr(val, "__qualname__", "")
            if not (callable(val) and "ProxyHandler.__init__" in qualname):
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


def _is_unmodified_stock_transport_handler(handler: Any, scheme: str) -> bool:
    if urllib.request.AbstractHTTPHandler.do_open is not _ORIG_ABSTRACT_DO_OPEN:
        return False
    inst_vars = vars(handler)
    if scheme == "http":
        return (
            type(handler) is urllib.request.HTTPHandler
            and urllib.request.HTTPHandler.http_open is _ORIG_HTTP_HANDLER_OPEN
            and not any(attr in inst_vars for attr in ("http_open", "do_open"))
        )
    if scheme == "https" and _HTTPS_HANDLER_CLS is not None:
        return (
            type(handler) is _HTTPS_HANDLER_CLS
            and getattr(_HTTPS_HANDLER_CLS, "https_open", None) is _ORIG_HTTPS_HANDLER_OPEN
            and not any(attr in inst_vars for attr in ("https_open", "do_open"))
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
        if isinstance(handler, _AttemptBoundaryTracker):
            return handler
    return None


def _find_winning_stock_transport_handler(opener: Any, scheme: str) -> Any | None:
    if scheme not in ("http", "https"):
        return None
    handle_open_map = getattr(opener, "handle_open", None)
    if not isinstance(handle_open_map, dict):
        return None
    if handle_open_map.get("default"):
        return None
    for handler in handle_open_map.get(scheme, ()):
        if getattr(handler, "_hermes_stock_proxy", False):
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


def _verified_stock_preconnect_failure(
    opener: Any,
    tracker: _AttemptBoundaryTracker | None,
    state: _StockPreconnectState,
    exc: urllib.error.URLError,
) -> bool:
    if tracker is None or tracker.passed_preconnect_boundary():
        return False
    for handler in getattr(opener, "handlers", ()):
        if isinstance(handler, SafeCredentialRedirectHandler) and handler._redirect_seen:
            return False
    reason = getattr(exc, "reason", None)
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
    bootstrap_mod = sys.modules.get("hermes_bootstrap")
    clear_fn = getattr(bootstrap_mod, "clear_dns_timeout_negative_cache", None)
    if callable(clear_fn):
        clear_fn(host)


_REQ_SELF_SENTINEL = object()
_REQ_VARS_SENTINEL = object()


@dataclass(frozen=True, slots=True)
class _RequestAttemptSnapshot:
    """Pristine pre-Attempt-1 Request object-graph snapshot restored before DNS retry."""

    can_restore: bool
    saved_vars: dict[str, Any] | None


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


def _build_standalone_memoryview(mv: memoryview, raw: bytes) -> memoryview:
    if len(raw) == 0 and mv.ndim == 1 and mv.format != "B":
        if not mv.readonly and len(mv.format) == 1 and mv.format in array.typecodes:
            return memoryview(array.array(mv.format))
        raise ValueError("unsupported empty typed memoryview")
    backing: bytes | bytearray = raw if mv.readonly else bytearray(raw)
    return _cast_memoryview_layout(memoryview(backing), mv.format, tuple(mv.shape), mv.ndim, len(raw))


def _clone_memoryview_into_memo(
    mv: memoryview,
    memo: dict[int, Any],
    backing_ref_counts: dict[int, int],
    standalone_mutable_backing_ids: set[int],
) -> None:
    if id(mv) in memo:
        return
    if not mv.c_contiguous:
        raise ValueError("non-contiguous memoryview")
    raw = mv.tobytes()
    rebuilt: memoryview | None = None
    backing_obj = mv.obj
    if backing_obj is not None:
        orig_view = memoryview(backing_obj)
        backing_id = id(backing_obj)
        if not orig_view.readonly:
            backing_ref_counts[backing_id] = backing_ref_counts.get(backing_id, 0) + 1
        if (not orig_view.readonly or mv.readonly) and orig_view.nbytes == len(raw) and orig_view.tobytes() == raw:
            copied_obj = copy.deepcopy(backing_obj, memo)
            cand = _cast_memoryview_layout(
                memoryview(copied_obj), mv.format, tuple(mv.shape), mv.ndim, len(raw)
            )
            rebuilt = cand.toreadonly() if (mv.readonly and not cand.readonly) else cand
        elif not orig_view.readonly:
            standalone_mutable_backing_ids.add(backing_id)
    if rebuilt is None:
        rebuilt = _build_standalone_memoryview(mv, raw)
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
    memo[id(mv)] = rebuilt
    memo.setdefault(id(memo), []).append((mv, backing_obj))


def _collect_graph_memoryviews(
    obj: Any,
    seen: set[int],
    stop_ids: frozenset[int],
    out: list[memoryview],
) -> None:
    obj_id = id(obj)
    if obj_id in seen or obj_id in stop_ids:
        return
    if isinstance(obj, memoryview):
        seen.add(obj_id)
        out.append(obj)
        return
    if isinstance(obj, dict):
        seen.add(obj_id)
        for key, val in obj.items():
            _collect_graph_memoryviews(key, seen, stop_ids, out)
            _collect_graph_memoryviews(val, seen, stop_ids, out)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        seen.add(obj_id)
        for item in obj:
            _collect_graph_memoryviews(item, seen, stop_ids, out)
    elif hasattr(obj, "__dict__") and not isinstance(obj, type):
        seen.add(obj_id)
        _collect_graph_memoryviews(vars(obj), seen, stop_ids, out)


def _clone_request_vars_graph(
    raw_vars: dict[str, Any],
    memo_seed: dict[int, Any],
    keepalive: list[Any],
) -> dict[str, Any]:
    memo: dict[int, Any] = dict(memo_seed)
    memo[id(memo)] = list(keepalive)
    stop_ids = frozenset(
        {_REQ_SELF_SENTINEL_ID, _REQ_VARS_SENTINEL_ID, *(id(x) for x in keepalive if x is not raw_vars)}
    )
    mvs: list[memoryview] = []
    _collect_graph_memoryviews(raw_vars, set(), stop_ids, mvs)
    backing_ref_counts: dict[int, int] = {}
    standalone_mutable_backing_ids: set[int] = set()
    for mv in mvs:
        _clone_memoryview_into_memo(mv, memo, backing_ref_counts, standalone_mutable_backing_ids)
    cloned = {copy.deepcopy(k, memo): copy.deepcopy(v, memo) for k, v in raw_vars.items()}
    for bid in standalone_mutable_backing_ids:
        if bid in memo or backing_ref_counts.get(bid, 0) > 1:
            raise ValueError("shared mutable sub-slice memoryview")
    return cloned


_REQ_SELF_SENTINEL_ID = id(_REQ_SELF_SENTINEL)
_REQ_VARS_SENTINEL_ID = id(_REQ_VARS_SENTINEL)


def _request_has_non_dict_slots(request: urllib.request.Request) -> bool:
    req_cls = type(request)
    if req_cls is urllib.request.Request:
        return False
    for base in req_cls.__mro__:
        if base in (urllib.request.Request, object):
            continue
        if vars(base).get("__slots__"):
            return True
    return False


def _capture_request_attempt_snapshot(request: urllib.request.Request) -> _RequestAttemptSnapshot:
    if _request_has_non_dict_slots(request):
        return _RequestAttemptSnapshot(can_restore=False, saved_vars=None)
    live_vars = vars(request)
    memo_seed = {id(request): _REQ_SELF_SENTINEL, id(live_vars): _REQ_VARS_SENTINEL}
    try:
        cloned_vars = _clone_request_vars_graph(live_vars, memo_seed, [request, live_vars])
    except Exception:  # health: allow BLE001 -- custom Request attributes can raise arbitrary Exception subclasses during copy/pickle
        return _RequestAttemptSnapshot(can_restore=False, saved_vars=None)
    return _RequestAttemptSnapshot(can_restore=True, saved_vars=cloned_vars)


def _prepare_restored_request_vars(
    request: urllib.request.Request,
    snapshot: _RequestAttemptSnapshot | None,
) -> dict[str, Any] | None:
    if snapshot is None or not snapshot.can_restore or snapshot.saved_vars is None:
        return None
    live_vars = vars(request)
    memo_seed = {_REQ_SELF_SENTINEL_ID: request, _REQ_VARS_SENTINEL_ID: live_vars}
    try:
        return _clone_request_vars_graph(snapshot.saved_vars, memo_seed, [request, live_vars])
    except Exception:  # health: allow BLE001 -- fail closed before backoff/mutation if second-pass attribute copy raises
        return None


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


def _open_with(opener, request: urllib.request.Request, timeout: float):
    """Open ``request`` with a cloned opener, carrying its ``addheaders`` on the first hop only."""
    initial_replayable = _is_replayable_request(request)
    for name, value in getattr(opener, "_hermes_initial_addheaders", ()):
        if not request.has_header(name):
            request.add_header(name, value)
    request_snapshot = _capture_request_attempt_snapshot(request) if initial_replayable else None

    is_bool_timeout = isinstance(timeout, bool)
    is_numeric_timeout = isinstance(timeout, (int, float)) and not is_bool_timeout
    has_numeric_timeout = is_numeric_timeout and timeout > 0
    deadline = (_urllib_clock() + float(timeout)) if has_numeric_timeout else None
    try:
        scheme, expected_host, _port = url_origin(request.full_url)
    except ValueError:
        scheme, expected_host = "", ""

    tracker = _find_opener_attempt_tracker(opener)
    stock_handler = _find_winning_stock_transport_handler(opener, scheme)
    attempt = 0
    current_timeout = timeout
    try:
        while True:
            if tracker is not None:
                tracker.bind_attempt_request(request)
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
                eligible = (
                    attempt < _DNS_TIMEOUT_RETRY_MAX_ATTEMPTS
                    and not is_bool_timeout
                    and not (is_numeric_timeout and not has_numeric_timeout)
                    and _is_eligible_for_dns_retry(
                        opener,
                        tracker,
                        state,
                        request,
                        exc,
                        expected_host,
                        request_snapshot=request_snapshot,
                    )
                )
                state.preconnect_reason = None
                if not eligible:
                    raise
                restored_vars = _prepare_restored_request_vars(request, request_snapshot)
                if restored_vars is None:
                    raise
                budget_ok, retry_timeout = _compute_post_backoff_retry_timeout(deadline, timeout)
                if not budget_ok:
                    raise
                inst_vars = vars(request)
                inst_vars.clear()
                inst_vars.update(restored_vars)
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
        if tracker is not None:
            tracker.clear_attempt_references()


__all__ = [
    "SafeCredentialRedirectHandler",
    "open_credentialed_url",
    "open_tls_or_loopback_url",
    "require_tls_or_loopback",
    "url_origin",
]
