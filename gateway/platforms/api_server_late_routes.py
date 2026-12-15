"""Post-freeze late plugin route registration and application wiring for ``APIServerAdapter``."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import threading
from typing import TYPE_CHECKING, Any

try:
    from aiohttp import web

    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False
    web = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from gateway.platforms.api_server import APIServerAdapter

logger = logging.getLogger(__name__)


class _LateRoutableRouterProxy:
    """Router proxy that delegates post-freeze ``add_route`` / ``add_*`` calls to ``adapter.register_api_route``."""

    def __init__(self, router: Any, adapter: APIServerAdapter) -> None:
        self._router = router
        self._adapter = adapter

    def add_route(self, method: str, path: str, handler: Any, **kwargs: Any) -> Any:
        if not self._router.frozen:
            return self._router.add_route(method, path, handler, **kwargs)
        self._adapter.register_api_route(method, path, handler)
        return None

    def add_get(
        self, path: str, handler: Any, *, name: str | None = None, allow_head: bool = True, **kwargs: Any
    ) -> Any:
        if not self._router.frozen:
            return self._router.add_get(path, handler, name=name, allow_head=allow_head, **kwargs)
        if allow_head:
            self._adapter.register_api_route("HEAD", path, handler)
        self._adapter.register_api_route("GET", path, handler)
        return None

    def add_post(self, path: str, handler: Any, **kwargs: Any) -> Any:
        return self.add_route("POST", path, handler, **kwargs)

    def add_put(self, path: str, handler: Any, **kwargs: Any) -> Any:
        return self.add_route("PUT", path, handler, **kwargs)

    def add_patch(self, path: str, handler: Any, **kwargs: Any) -> Any:
        return self.add_route("PATCH", path, handler, **kwargs)

    def add_delete(self, path: str, handler: Any, **kwargs: Any) -> Any:
        return self.add_route("DELETE", path, handler, **kwargs)

    def add_head(self, path: str, handler: Any, **kwargs: Any) -> Any:
        return self.add_route("HEAD", path, handler, **kwargs)

    def add_options(self, path: str, handler: Any, **kwargs: Any) -> Any:
        return self.add_route("OPTIONS", path, handler, **kwargs)

    def add_routes(self, routes: Any) -> list[Any]:
        if not self._router.frozen:
            return list(self._router.add_routes(routes))
        registered: list[Any] = []
        for route_def in routes:
            reg = route_def.register(self)
            if reg:
                registered.extend(reg)
        return registered

    def __getattr__(self, name: str) -> Any:
        return getattr(self._router, name)


class _LateCleanupCtxProxy:
    """``app.cleanup_ctx`` proxy that schedules async cleanup generators when ``app`` is already frozen."""

    def __init__(self, app: Any, adapter: APIServerAdapter) -> None:
        self._app = app
        self._adapter = adapter

    def append(self, ctx_factory: Any) -> None:
        if not self._app.frozen:
            self._app.cleanup_ctx.append(ctx_factory)
            return
        register_late_cleanup_ctx(self._adapter, ctx_factory)

    def __iter__(self):
        return iter(self._app.cleanup_ctx)

    def __len__(self) -> int:
        return len(self._app.cleanup_ctx)

    def __getitem__(self, item: Any) -> Any:
        return self._app.cleanup_ctx[item]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._app.cleanup_ctx, name)


class _LateRoutableAppProxy:
    """``web.Application`` proxy handed to plugin handler factories so post-freeze rewires succeed."""

    def __init__(self, app: Any, adapter: APIServerAdapter) -> None:
        self._app = app
        self._router_proxy = _LateRoutableRouterProxy(app.router, adapter)
        self._cleanup_ctx_proxy = _LateCleanupCtxProxy(app, adapter)

    @property
    def router(self) -> _LateRoutableRouterProxy:
        return self._router_proxy

    @property
    def cleanup_ctx(self) -> _LateCleanupCtxProxy:
        return self._cleanup_ctx_proxy

    def __getitem__(self, key: Any) -> Any:
        return self._app[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        self._app[key] = value

    def __delitem__(self, key: Any) -> None:
        del self._app[key]

    def __contains__(self, key: Any) -> bool:
        return key in self._app

    def get(self, key: Any, default: Any = None) -> Any:
        return self._app.get(key, default)

    def __iter__(self):
        return iter(self._app)

    def __len__(self) -> int:
        return len(self._app)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._app, name)


def init_state(adapter: APIServerAdapter) -> None:
    """Initialize late-route and cleanup-context state on ``adapter``."""
    adapter._late_api_routes = {}
    adapter._late_api_router = None
    adapter._late_api_routes_lock = threading.RLock()
    adapter._late_cleanup_generators = []
    adapter._plugin_app_proxy = None


def register_api_route(adapter: APIServerAdapter, method: str, path: str, handler: Any) -> None:
    """Register or replace an HTTP route in ``adapter``'s in-memory late-route dispatch table."""
    if not AIOHTTP_AVAILABLE:
        return
    norm_method = str(method or "*").strip().upper() or "*"
    norm_path = str(path or "/").strip() or "/"
    if not norm_path.startswith("/"):
        norm_path = f"/{norm_path}"
    with adapter._late_api_routes_lock:
        adapter._late_api_routes[(norm_method, norm_path)] = handler
        _rebuild_late_api_router_locked(adapter)


def _rebuild_late_api_router_locked(adapter: APIServerAdapter) -> None:
    if not AIOHTTP_AVAILABLE or not adapter._late_api_routes:
        adapter._late_api_router = None
        return
    dispatcher = web.UrlDispatcher()
    ordered_items = sorted(
        adapter._late_api_routes.items(),
        key=lambda item: (1 if item[0][0] == "*" else 0),
    )
    for (method, path), route_handler in ordered_items:
        with suppress(RuntimeError):
            dispatcher.add_route(method, path, route_handler)
    for (method, path), route_handler in ordered_items:
        if path.startswith("/p/{profile}"):
            continue
        mirror_path = f"/p/{{profile}}{path}"
        if (
            (method, mirror_path) not in adapter._late_api_routes
            and ("*", mirror_path) not in adapter._late_api_routes
        ):
            with suppress(RuntimeError):
                dispatcher.add_route(method, mirror_path, route_handler)
    adapter._late_api_router = dispatcher


def make_late_route_middleware(adapter: APIServerAdapter):
    """Dispatch routes registered into ``adapter._late_api_routes`` after ``app.router`` froze."""
    @web.middleware
    async def late_route_middleware(request: web.Request, handler):
        late_router = adapter._late_api_router
        if late_router is not None:
            late_match = await late_router.resolve(request)
            if late_match.http_exception is None:
                app = request.app
                late_match.add_app(app)
                late_match.freeze()
                request._match_info = late_match
                if isinstance(getattr(request, "_cache", None), dict):
                    request._cache["match_info"] = late_match
                return await late_match.handler(request)
            if isinstance(late_match.http_exception, web.HTTPMethodNotAllowed):
                native_exc = getattr(request.match_info, "http_exception", None)
                native_handler = getattr(request.match_info, "handler", None)
                is_profile_catchall = getattr(native_handler, "__func__", None) is getattr(
                    adapter._handle_profile_ingress, "__func__", None
                )
                if isinstance(native_exc, web.HTTPMethodNotAllowed):
                    raise web.HTTPMethodNotAllowed(
                        request.method,
                        late_match.http_exception.allowed_methods | native_exc.allowed_methods,
                    )
                if native_exc is not None or is_profile_catchall:
                    raise late_match.http_exception
        return await handler(request)

    return late_route_middleware


def build_api_application(
    adapter: APIServerAdapter, *, max_request_bytes: int, middlewares: tuple[Any, ...]
) -> Any:
    """Create ``web.Application`` with ``middlewares`` + late-route dispatch and register core + ``/p/{profile}`` routes."""
    mws = [mw for mw in (*middlewares, make_late_route_middleware(adapter)) if mw is not None]
    app = web.Application(middlewares=mws, client_max_size=max_request_bytes)
    for method, path, handler in adapter._http_route_table():
        app.router.add_route(method, path, handler)
        app.router.add_route(method, f"/p/{{profile}}{path}", handler)
    # Registered LAST so every native mirror above wins: anything else under /p/<profile>/ is a
    # secondary profile's inbound-port platform (Twilio, LINE, Teams, ...) served on this listener.
    app.router.add_route("*", "/p/{profile}/{tail:.*}", adapter._handle_profile_ingress)
    # After native routes: Relay bootstrap shims feature-detect on this key and must
    # no-op rather than shadow the native session-control handlers.
    app["api_server_adapter"] = adapter
    if adapter.gateway_runner is not None:
        app["gateway_runner"] = adapter.gateway_runner
    return app


def wrap_plugin_app(adapter: APIServerAdapter, native: Any) -> Any:
    """Wrap ``web.Application`` in ``_LateRoutableAppProxy`` for plugin handler factories."""
    if AIOHTTP_AVAILABLE and isinstance(native, web.Application):
        if adapter._plugin_app_proxy is None or adapter._plugin_app_proxy._app is not native:
            adapter._plugin_app_proxy = _LateRoutableAppProxy(native, adapter)
        return adapter._plugin_app_proxy
    return native


def reset_app_proxy(adapter: APIServerAdapter) -> None:
    adapter._plugin_app_proxy = None


def register_late_cleanup_ctx(adapter: APIServerAdapter, ctx_factory: Any) -> None:
    app = adapter._app
    if app is None:
        return

    async def _start_ctx() -> None:
        try:
            agen = ctx_factory(app)
            await agen.__anext__()
            adapter._late_cleanup_generators.append(agen)
        except StopAsyncIteration:
            return
        except Exception:
            logger.warning("[%s] Late plugin cleanup_ctx startup failed", adapter.name, exc_info=True)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    adapter._track_background_task(loop.create_task(_start_ctx()))


async def cleanup_late_contexts(adapter: APIServerAdapter) -> None:
    gens = list(reversed(adapter._late_cleanup_generators))
    adapter._late_cleanup_generators.clear()
    for agen in gens:
        try:
            await agen.__anext__()
        except StopAsyncIteration:
            pass
        except Exception:
            logger.debug("[%s] Late plugin cleanup_ctx teardown error", adapter.name, exc_info=True)
        finally:
            try:
                await agen.aclose()
            except Exception:
                logger.debug("[%s] Late plugin cleanup_ctx close error", adapter.name, exc_info=True)
