"""Process bootstrap for Hermes entry points: Windows UTF-8 stdio and ANSI console, import-path
hardening, durable lazy-install target, and dual-stack (Happy Eyeballs) connects.

Windows binds stdio to the console code page (cp1252), so ``print("café")`` raises
``UnicodeEncodeError``, and Python children inherit the same default unless
``PYTHONUTF8``/``PYTHONIOENCODING`` are set. Import this module first in every entry
point (``hermes``, ``hermes-agent``, ``hermes-acp``, ``gateway.run``, ``batch_runner``,
``cron/scheduler``). It does NOT re-exec with ``-X utf8``: ``open()`` in the current
process still needs an explicit ``encoding="utf-8"`` (ruff ``PLW1514``). POSIX is left
alone deliberately — users' ``LANG``/``LC_*`` choices are respected.

Stdlib only: entry points import this before ``harden_import_path()`` runs, so nothing
here may pull in a Hermes package that a project-local directory could shadow.
"""

from __future__ import annotations
from typing import Any

from collections import OrderedDict
import asyncio
import concurrent.futures
import contextlib
import errno
import importlib.abc
import importlib.util
import logging
import os
import queue
import selectors
import shutil
import socket
import sys
import threading
import time
import types

_IS_WINDOWS = sys.platform == "win32"
_bootstrap_applied = False
_HAPPY_EYEBALLS_DELAY_SECONDS = 0.25
_URLLIB3_CONNECTION_MODULE = "urllib3.util.connection"

_DNS_RESOLVER_TIMEOUT_S = 3.0
_DNS_RESOLVER_MAX_WORKERS = 8
_DNS_MAX_UNFINISHED_WORKERS_PER_KEY = 2
_DNS_CACHE_POSITIVE_TTL_S = 30.0
_DNS_CACHE_NEGATIVE_TTL_S = 3.0
_DNS_CACHE_STALE_MAX_AGE_S = 1800.0
_DNS_CACHE_MAX_ENTRIES = 256
_DNS_SYNC_LOOP_WARN_INTERVAL_S = 60.0
_DNS_STALE_WARN_INTERVAL_S = 60.0
_DNS_TIMEOUT_MSG_PREFIX = "DNS resolution timed out for "
_DNS_INSTRUMENTATION_FRAMES = frozenset({
    "_run_tracked_open_attempt",
    "_tracked_do_open",
    "_tracked_preconnect_connect",
    "_tracked_preconnect_send",
})
_DNS_CACHE_TEST_ENABLED = False
_dns_clock = time.monotonic
_BOOTSTRAP_FILE_NORM = os.path.normcase(os.path.abspath(__file__))
_BOOTSTRAP_REPO_PREFIX = os.path.normcase(os.path.dirname(os.path.abspath(__file__))).rstrip("\\/") + os.sep


class _DaemonDnsResolverPool:
    """Bounded daemon-thread resolver pool so hung OS getaddrinfo calls never block interpreter exit."""

    def __init__(self, max_workers: int) -> None:
        self._max_workers = max(1, int(max_workers))
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[tuple[concurrent.futures.Future[Any], Any]] = queue.SimpleQueue()
        self._workers = 0
        self._idle = 0

    def _worker_loop(self) -> None:
        while True:
            with self._lock:
                self._idle += 1
            fut, fn = self._queue.get()
            with self._lock:
                self._idle -= 1
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                res = fn()
            except BaseException as exc:  # health: allow BLE001 -- transfer any resolver exception onto Future
                fut.set_exception(exc)
            else:
                fut.set_result(res)

    def submit(self, fn) -> concurrent.futures.Future[Any]:
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        spawn_idx: int | None = None
        with self._lock:
            if self._idle == 0 and self._workers < self._max_workers:
                self._workers += 1
                spawn_idx = self._workers
        if spawn_idx is not None:
            t = threading.Thread(  # health: allow HX012 -- hermes_bootstrap is stdlib-only and process-wide DNS workers carry no profile ContextVars
                target=self._worker_loop,
                name=f"hermes-dns-resolve-{spawn_idx}",
                daemon=True,
            )
            t.start()
        self._queue.put((fut, fn))
        return fut


class _DnsFlight:
    """In-flight singleflight DNS lookup handle with retirement and submission-sequence fencing."""

    __slots__ = ("future", "gen", "retired", "started_at", "submit_seq")

    def __init__(self, gen: int, submit_seq: int, started_at: float) -> None:
        self.gen = gen
        self.submit_seq = submit_seq
        self.started_at = started_at
        self.retired = False
        self.future: concurrent.futures.Future[Any] | None = None


_DNS_RESOLVER_POOL = _DaemonDnsResolverPool(_DNS_RESOLVER_MAX_WORKERS)
_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE: OrderedDict[tuple[Any, int, int], tuple[Any, ...]] = OrderedDict()
_DNS_LAST_GOOD: OrderedDict[tuple[Any, int, int], tuple[Any, ...]] = OrderedDict()
_DNS_IN_FLIGHT: dict[tuple[Any, int, int], _DnsFlight] = {}
_DNS_UNFINISHED_BY_KEY: dict[tuple[Any, int, int], list[_DnsFlight]] = {}
_DNS_ACTIVE_PUB_SEQ: dict[tuple[Any, int, int], int] = {}
_DNS_PUBLISHED_SEQ: OrderedDict[tuple[Any, int, int], int] = OrderedDict()
_DNS_CACHE_GEN: int = 0
_DNS_SUBMIT_SEQ: int = 0
_DNS_WARN_LAST: dict[tuple[str, str], float] = {}
_DNS_STALE_WARN_LAST: OrderedDict[tuple[str, int, int], float] = OrderedDict()


def _dns_cache_enabled() -> bool:
    if _DNS_CACHE_TEST_ENABLED:
        return True
    return os.environ.get("PYTEST_CURRENT_TEST") is None


def _normalize_dns_host(host: Any) -> str:
    return str(host).strip().lower().rstrip(".")


def _tag_dns_timeout_error(err: TimeoutError, host: Any) -> TimeoutError:
    if type(err) is TimeoutError:
        err._hermes_dns_timeout = True  # type: ignore[attr-defined]
        err._hermes_dns_host = _normalize_dns_host(host)  # type: ignore[attr-defined]
    return err


def invalidate_dns_cache() -> None:
    """Clear cached Happy-Eyeballs DNS lookups, stale fallback, in-flight map, and warning rate-limit windows."""
    global _DNS_CACHE_GEN
    with _DNS_CACHE_LOCK:
        _DNS_CACHE_GEN += 1
        _DNS_CACHE.clear()
        _DNS_LAST_GOOD.clear()
        _DNS_IN_FLIGHT.clear()
        _DNS_ACTIVE_PUB_SEQ.clear()
        _DNS_PUBLISHED_SEQ.clear()
        _DNS_WARN_LAST.clear()
        _DNS_STALE_WARN_LAST.clear()


def clear_dns_timeout_negative_cache(host: Any) -> int:
    """Remove only negative TimeoutError DNS cache entries for normalized ``host``."""
    if not isinstance(host, str):
        return 0
    norm_host = host.strip().lower().rstrip(".")
    if not norm_host:
        return 0
    removed = 0
    with _DNS_CACHE_LOCK:
        for key, entry in list(_DNS_CACHE.items()):
            ok, payload = entry[1], entry[2]
            if ok:
                continue
            key_host = key[0][0] if (isinstance(key, tuple) and key and isinstance(key[0], tuple) and key[0]) else None
            if not isinstance(key_host, str) or key_host.strip().lower().rstrip(".") != norm_host:
                continue
            exc_cls = payload[0] if (isinstance(payload, tuple) and payload) else None
            if isinstance(exc_cls, type) and issubclass(exc_cls, TimeoutError):
                _DNS_CACHE.pop(key, None)
                removed += 1
    return removed


def _lru_put_locked(mapping: OrderedDict[Any, Any], key: Any, value: Any) -> None:
    mapping.pop(key, None)
    while len(mapping) >= _DNS_CACHE_MAX_ENTRIES:
        mapping.popitem(last=False)
    mapping[key] = value


def _current_published_seq_locked(cache_key: tuple[Any, int, int]) -> int:
    best = max(_DNS_ACTIVE_PUB_SEQ.get(cache_key, 0), _DNS_PUBLISHED_SEQ.get(cache_key, 0))
    cached = _DNS_CACHE.get(cache_key)
    if cached is not None and len(cached) >= 4:
        best = max(best, int(cached[3]))
    last_good = _DNS_LAST_GOOD.get(cache_key)
    if last_good is not None and len(last_good) >= 3:
        best = max(best, int(last_good[2]))
    return best


def _record_published_seq_locked(cache_key: tuple[Any, int, int], pub_seq: int) -> None:
    _lru_put_locked(_DNS_PUBLISHED_SEQ, cache_key, pub_seq)
    if cache_key in _DNS_UNFINISHED_BY_KEY:
        _DNS_ACTIVE_PUB_SEQ[cache_key] = max(_DNS_ACTIVE_PUB_SEQ.get(cache_key, 0), pub_seq)


def _dns_cache_put_locked(
    key: tuple[Any, int, int],
    expires_at: float,
    ok: bool,
    payload: Any,
    pub_seq: int | None = None,
) -> None:
    resolved_seq = _current_published_seq_locked(key) if pub_seq is None else pub_seq
    _lru_put_locked(_DNS_CACHE, key, (expires_at, ok, payload, resolved_seq))


def _should_emit_stale_warn_locked(warn_key: tuple[str, int, int], now: float) -> bool:
    last_warn = _DNS_STALE_WARN_LAST.get(warn_key)
    if last_warn is not None and (now - last_warn) < _DNS_STALE_WARN_INTERVAL_S:
        _DNS_STALE_WARN_LAST.move_to_end(warn_key)
        return False
    _lru_put_locked(_DNS_STALE_WARN_LAST, warn_key, now)
    return True


def _find_dns_caller_frame() -> tuple[str, str]:
    cur: types.FrameType | None = sys._getframe(1)
    fallback = ("<unknown>:0:<unknown>", "<unknown>:<unknown>")
    try:
        while cur is not None:
            if cur.f_code.co_name in _DNS_INSTRUMENTATION_FRAMES:
                cur = cur.f_back
                continue
            raw_file = cur.f_code.co_filename or ""
            norm_file = os.path.normcase(os.path.abspath(raw_file)) if raw_file and not raw_file.startswith("<") else ""
            if norm_file and norm_file != _BOOTSTRAP_FILE_NORM:
                if fallback[0].startswith("<unknown>"):
                    base = os.path.basename(raw_file.replace("\\", "/")) or raw_file
                    fallback = (f"{base}:{cur.f_lineno}:{cur.f_code.co_name}", f"{base}:{cur.f_code.co_name}")
                if norm_file.startswith(_BOOTSTRAP_REPO_PREFIX):
                    rel = os.path.abspath(raw_file)[len(_BOOTSTRAP_REPO_PREFIX):].replace("\\", "/")
                    return (f"{rel}:{cur.f_lineno}:{cur.f_code.co_name}", f"{rel}:{cur.f_code.co_name}")
            cur = cur.f_back
        return fallback
    finally:
        cur = None


def _maybe_warn_event_loop_sync_dns(host: Any, port: Any) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    caller, caller_bucket = _find_dns_caller_frame()
    warn_key = (str(host), caller_bucket)
    now = _dns_clock()
    with _DNS_CACHE_LOCK:
        last_ts = _DNS_WARN_LAST.get(warn_key)
        if last_ts is not None and (now - last_ts) < _DNS_SYNC_LOOP_WARN_INTERVAL_S:
            return
        _DNS_WARN_LAST[warn_key] = now
    logging.getLogger("hermes_bootstrap").warning(
        "[EVENT_LOOP_SYNC_DNS] host=%s port=%s caller=%s", host, port, caller
    )


def _dns_cache_get_locked(cache_key: tuple[Any, int, int], host: Any, now: float) -> list[tuple] | None:
    item = _DNS_CACHE.get(cache_key)
    if item is None:
        return None
    exp, ok, payload = item[0], item[1], item[2]
    if now >= exp:
        _DNS_CACHE.pop(cache_key, None)
        return None
    _DNS_CACHE.move_to_end(cache_key)
    if ok:
        return list(payload)
    exc_cls, exc_args = payload
    err = exc_cls(*exc_args)
    if isinstance(exc_cls, type) and issubclass(exc_cls, TimeoutError):
        _tag_dns_timeout_error(err, host)
    raise err


def _prune_unfinished_flights_locked(
    cache_key: tuple[Any, int, int],
    exclude: _DnsFlight | None = None,
) -> list[_DnsFlight]:
    live = [
        f
        for f in _DNS_UNFINISHED_BY_KEY.get(cache_key, ())
        if f is not exclude and f.future is not None and not f.future.done()
    ]
    if live:
        _DNS_UNFINISHED_BY_KEY[cache_key] = live
    else:
        _DNS_UNFINISHED_BY_KEY.pop(cache_key, None)
        _DNS_ACTIVE_PUB_SEQ.pop(cache_key, None)
    return live


def _finish_dns_flight(
    cache_key: tuple[Any, int, int],
    flight: _DnsFlight,
    res: list[tuple] | None,
    os_err: OSError | None,
) -> None:
    with _DNS_CACHE_LOCK:
        published_seq = _current_published_seq_locked(cache_key)
        _prune_unfinished_flights_locked(cache_key, exclude=flight)
        if _DNS_IN_FLIGHT.get(cache_key) is flight:
            _DNS_IN_FLIGHT.pop(cache_key, None)
        if _DNS_CACHE_GEN != flight.gen or not _dns_cache_enabled():
            return
        if flight.submit_seq <= published_seq:
            return
        done_now = _dns_clock()
        if os_err is not None:
            _record_published_seq_locked(cache_key, flight.submit_seq)
            _dns_cache_put_locked(
                cache_key,
                done_now + _DNS_CACHE_NEGATIVE_TTL_S,
                False,
                (type(os_err), os_err.args),
                pub_seq=flight.submit_seq,
            )
            _DNS_LAST_GOOD.pop(cache_key, None)
        elif res is not None:
            infos_tuple = tuple(res)
            _record_published_seq_locked(cache_key, flight.submit_seq)
            _dns_cache_put_locked(
                cache_key,
                done_now + _DNS_CACHE_POSITIVE_TTL_S,
                True,
                infos_tuple,
                pub_seq=flight.submit_seq,
            )
            _lru_put_locked(_DNS_LAST_GOOD, cache_key, (done_now, infos_tuple, flight.submit_seq))


def _acquire_dns_flight_locked(
    cache_key: tuple[Any, int, int],
    host: Any,
    port: Any,
    family: int,
    socktype: int,
    now: float,
) -> tuple[_DnsFlight, concurrent.futures.Future[Any]]:
    global _DNS_SUBMIT_SEQ
    existing = _DNS_IN_FLIGHT.get(cache_key)
    if existing is not None:
        if (
            existing.gen == _DNS_CACHE_GEN
            and not existing.retired
            and existing.future is not None
            and not existing.future.done()
            and (now - existing.started_at) < _DNS_RESOLVER_TIMEOUT_S
        ):
            return existing, existing.future
        existing.retired = True
        _DNS_IN_FLIGHT.pop(cache_key, None)

    prior_pub_seq = _current_published_seq_locked(cache_key)
    live_flights = _prune_unfinished_flights_locked(cache_key)
    if len(live_flights) >= _DNS_MAX_UNFINISHED_WORKERS_PER_KEY:
        for candidate in reversed(live_flights):
            if candidate.gen == _DNS_CACHE_GEN and candidate.future is not None:
                return candidate, candidate.future
        _DNS_SUBMIT_SEQ += 1
        capped = _DnsFlight(_DNS_CACHE_GEN, _DNS_SUBMIT_SEQ, now)
        capped.retired = True
        failed_fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        failed_fut.set_exception(_tag_dns_timeout_error(TimeoutError(f"{_DNS_TIMEOUT_MSG_PREFIX}{host}"), host))
        capped.future = failed_fut
        return capped, failed_fut

    _DNS_SUBMIT_SEQ += 1
    flight = _DnsFlight(_DNS_CACHE_GEN, _DNS_SUBMIT_SEQ, now)

    def _run_lookup() -> list[tuple]:
        res: list[tuple] | None = None
        os_err: OSError | None = None
        try:
            res = socket.getaddrinfo(host, port, family=family, type=socktype)
            return res
        except TimeoutError:
            raise
        except OSError as exc:
            os_err = exc
            raise
        finally:
            _finish_dns_flight(cache_key, flight, res, os_err)

    fut = _DNS_RESOLVER_POOL.submit(_run_lookup)
    flight.future = fut
    live_flights.append(flight)
    _DNS_UNFINISHED_BY_KEY[cache_key] = live_flights
    _DNS_ACTIVE_PUB_SEQ[cache_key] = max(_DNS_ACTIVE_PUB_SEQ.get(cache_key, 0), prior_pub_seq)
    _DNS_IN_FLIGHT[cache_key] = flight
    return flight, fut


def _consume_stale_fallback_locked(
    cache_key: tuple[Any, int, int],
    host: Any,
    family: int,
    socktype: int,
    now: float,
) -> tuple[list[tuple] | None, float, bool]:
    last_good = _DNS_LAST_GOOD.get(cache_key)
    if last_good is None:
        return (None, 0.0, False)
    stored_at, stale_infos = last_good[0], last_good[1]
    age = now - stored_at
    if 0.0 <= age <= _DNS_CACHE_STALE_MAX_AGE_S:
        _DNS_LAST_GOOD.move_to_end(cache_key)
        cached = _DNS_CACHE.get(cache_key)
        if cached is not None and not cached[1]:
            exc_cls = cached[2][0] if (isinstance(cached[2], tuple) and cached[2]) else None
            if isinstance(exc_cls, type) and issubclass(exc_cls, TimeoutError):
                _DNS_CACHE.pop(cache_key, None)
        warn_key = (str(host), int(family), int(socktype))
        return (list(stale_infos), age, _should_emit_stale_warn_locked(warn_key, now))
    if age > _DNS_CACHE_STALE_MAX_AGE_S:
        _DNS_LAST_GOOD.pop(cache_key, None)
    return (None, 0.0, False)


def _recheck_post_timeout_cache_locked(
    cache_key: tuple[Any, int, int],
    now: float,
) -> list[tuple] | None:
    cached_item = _DNS_CACHE.get(cache_key)
    if cached_item is None or now >= cached_item[0]:
        return None
    c_ok, c_payload = cached_item[1], cached_item[2]
    if c_ok:
        _DNS_CACHE.move_to_end(cache_key)
        return list(c_payload)
    exc_cls, exc_args = c_payload
    if isinstance(exc_cls, type) and not issubclass(exc_cls, TimeoutError):
        _DNS_CACHE.move_to_end(cache_key)
        raise exc_cls(*exc_args)
    return None


def _resolve_timeout_outcome_locked(
    cache_key: tuple[Any, int, int],
    host: Any,
    family: int,
    socktype: int,
    msg: str,
    flight: _DnsFlight,
) -> tuple[list[tuple] | None, float, bool]:
    flight.retired = True
    if _DNS_IN_FLIGHT.get(cache_key) is flight:
        _DNS_IN_FLIGHT.pop(cache_key, None)
    if _DNS_CACHE_GEN != flight.gen:
        return (None, 0.0, False)
    timeout_now = _dns_clock()
    late_published = _recheck_post_timeout_cache_locked(cache_key, timeout_now)
    if late_published is not None:
        return (late_published, 0.0, False)
    stale_infos, stale_age_s, emit_warn = _consume_stale_fallback_locked(
        cache_key, host, family, socktype, timeout_now
    )
    published_seq = _current_published_seq_locked(cache_key)
    if stale_infos is None and flight.submit_seq > published_seq:
        _dns_cache_put_locked(
            cache_key,
            timeout_now + _DNS_CACHE_NEGATIVE_TTL_S,
            False,
            (TimeoutError, (msg,)),
            pub_seq=published_seq,
        )
    return (stale_infos, stale_age_s, emit_warn)


def _handle_dns_timeout(
    cache_key: tuple[Any, int, int],
    host: Any,
    port: Any,
    family: int,
    socktype: int,
    eff_timeout: float,
    cache_on: bool,
    flight: _DnsFlight | None,
) -> list[tuple]:
    msg = f"{_DNS_TIMEOUT_MSG_PREFIX}{host}"
    recovered: list[tuple] | None = None
    stale_age_s = 0.0
    emit_warn = False
    if cache_on and flight is not None:
        with _DNS_CACHE_LOCK:
            recovered, stale_age_s, emit_warn = _resolve_timeout_outcome_locked(
                cache_key, host, family, socktype, msg, flight
            )
    if recovered is not None:
        if emit_warn:
            logging.getLogger("hermes_bootstrap").warning(
                "[DNS_STALE_FALLBACK] host=%s port=%s stale_age_s=%.1f timeout_s=%.2f",
                host,
                port,
                stale_age_s,
                eff_timeout,
            )
        return recovered
    raise _tag_dns_timeout_error(TimeoutError(msg), host) from None


def _resolve_addrinfos_bounded(
    host: Any,
    port: Any,
    *,
    timeout: float | None,
    family: int = 0,
    socktype: int = socket.SOCK_STREAM,
) -> list[tuple]:
    cache_on = _dns_cache_enabled()
    cache_key = ((host, port), int(family), int(socktype))
    flight: _DnsFlight | None = None
    if cache_on:
        with _DNS_CACHE_LOCK:
            now = _dns_clock()
            cached = _dns_cache_get_locked(cache_key, host, now)
            if cached is not None:
                return cached
            flight, fut = _acquire_dns_flight_locked(cache_key, host, port, family, socktype, now)
        _maybe_warn_event_loop_sync_dns(host, port)
    else:
        _maybe_warn_event_loop_sync_dns(host, port)
        fut = _DNS_RESOLVER_POOL.submit(lambda: socket.getaddrinfo(host, port, family=family, type=socktype))

    eff_timeout = (
        min(float(timeout), _DNS_RESOLVER_TIMEOUT_S)
        if (timeout is not None and timeout > 0)
        else _DNS_RESOLVER_TIMEOUT_S
    )
    try:
        infos = fut.result(timeout=eff_timeout)
    except (concurrent.futures.TimeoutError, TimeoutError):
        return _handle_dns_timeout(cache_key, host, port, family, socktype, eff_timeout, cache_on, flight)
    return list(infos)


def _interleave_addrinfos(addrinfos: list[tuple]) -> list[tuple]:
    """Round-robin the resolved address families (deduped), preserving resolver order within each."""
    queues: dict[int, list[tuple]] = {}
    seen: set[tuple] = set()
    for addrinfo in addrinfos:
        family, socktype, proto, _canonname, sockaddr = addrinfo
        if (family, socktype, proto, sockaddr) not in seen:
            seen.add((family, socktype, proto, sockaddr))
            queues.setdefault(family, []).append(addrinfo)
    interleaved: list[tuple] = []
    while any(queues.values()):
        interleaved.extend(queue.pop(0) for queue in queues.values() if queue)
    return interleaved


def _quiet_unregister(selector, sock) -> None:
    try:
        selector.unregister(sock)
    except Exception:
        pass


def _happy_eyeballs_create_connection(address: tuple[str, int], timeout: float | None,
                                      source_address: tuple[str, int] | None = None, socket_options=()):
    """RFC 8305-style connect: staggered non-blocking attempts across families.

    ``socket.create_connection`` tries addresses serially, so broken-but-
    advertised IPv6 can burn the whole timeout per AAAA record before IPv4.
    """
    host, port = address
    addrinfos = _interleave_addrinfos(
        _resolve_addrinfos_bounded(host, port, timeout=timeout, socktype=socket.SOCK_STREAM)
    )
    if not addrinfos:
        raise OSError(f"getaddrinfo returned no addresses for {host}")

    selector = selectors.DefaultSelector()
    active: set[socket.socket] = set()
    winner = None
    last_error: OSError | None = None
    deadline = None if timeout is None else time.monotonic() + max(timeout, 0.0)
    next_launch = time.monotonic()
    pending = list(addrinfos)
    in_progress = {0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR, getattr(errno, "WSAEWOULDBLOCK", 10035)}

    def start_attempt(addrinfo):
        family, socktype, proto, _canonname, sockaddr = addrinfo
        candidate = socket.socket(family, socktype, proto)
        try:
            if source_address is not None:
                local_infos = _resolve_addrinfos_bounded(
                    source_address[0], source_address[1], timeout=timeout, family=family, socktype=socktype
                )
                if not local_infos:
                    raise OSError(f"getaddrinfo returned no local {family} address for {source_address[0]}")
                candidate.bind(local_infos[0][4])
            candidate.setblocking(False)
            result = candidate.connect_ex(sockaddr)
            if result in (0, errno.EISCONN):
                return candidate
            if result not in in_progress:
                raise OSError(result, os.strerror(result))
            selector.register(candidate, selectors.EVENT_WRITE)
            active.add(candidate)
            return None
        except Exception:
            candidate.close()
            raise

    try:
        while pending or active:
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise TimeoutError("timed out")
            if pending and now >= next_launch:
                try:
                    winner = start_attempt(pending.pop(0))
                except OSError as exc:
                    last_error = exc
                    if not active:
                        next_launch = now
                    continue
                if winner is not None:
                    break
                next_launch = now + _HAPPY_EYEBALLS_DELAY_SECONDS
            wait_timeout = None if deadline is None else max(0.0, deadline - now)
            if pending:
                until_launch = max(0.0, next_launch - now)
                wait_timeout = until_launch if wait_timeout is None else min(wait_timeout, until_launch)
            for key, _mask in selector.select(wait_timeout):
                candidate = key.fileobj
                error_code = candidate.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                selector.unregister(candidate)
                active.discard(candidate)
                if error_code == 0:
                    winner = candidate
                    break
                candidate.close()
                last_error = OSError(error_code, os.strerror(error_code))
            if winner is not None:
                break
            if not active and pending:
                next_launch = time.monotonic()

        if winner is None:
            raise last_error if last_error is not None else OSError(f"Could not connect to {host}:{port}")
        _quiet_unregister(selector, winner)
        active.discard(winner)
        winner.settimeout(timeout)
        for option in socket_options or ():
            winner.setsockopt(*option)
        winner.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return winner
    finally:
        for candidate in active:
            _quiet_unregister(selector, candidate)
            candidate.close()
        selector.close()


def _patch_urllib3_create_connection(module) -> None:
    """Point ``urllib3.util.connection.create_connection`` (its own serial walker) at the racer."""
    if getattr(module.create_connection, "_hermes_happy_eyeballs", False):
        return
    urllib3_sentinel = module._DEFAULT_TIMEOUT

    def _urllib3_racer(address, timeout=urllib3_sentinel, source_address=None, socket_options=None):
        effective = socket.getdefaulttimeout() if timeout is urllib3_sentinel else timeout
        # OSError = every candidate failed (identical to the serial original); anything else is a
        # racer bug and must surface rather than silently fall back to the serial stall.
        return _happy_eyeballs_create_connection(
            address, effective, source_address=source_address, socket_options=tuple(socket_options or ()))

    _urllib3_racer._hermes_happy_eyeballs = True  # type: ignore[attr-defined]
    module.create_connection = _urllib3_racer


class _Urllib3ConnectionPatcher(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """One-shot import hook: patch urllib3's connect walker the moment the module loads.

    Importing urllib3 eagerly costs ~50 ms on every CLI start, and ``hermes`` / the TUI
    gateway never load it unless something actually calls ``requests``.
    """

    def find_spec(self, fullname, path, target=None):
        if fullname != _URLLIB3_CONNECTION_MODULE:
            return None
        if self in sys.meta_path:
            sys.meta_path.remove(self)
        spec = importlib.util.find_spec(fullname)
        if spec is None or spec.loader is None:
            return None
        self._inner = spec.loader
        spec.loader = self
        return spec

    def create_module(self, spec):
        return self._inner.create_module(spec)

    def exec_module(self, module):
        self._inner.exec_module(module)
        _patch_urllib3_create_connection(module)


def install_happy_eyeballs_socket_connect() -> None:
    """Race IPv6/IPv4 for every sync TCP connect in the process (RFC 8305, #114265).

    The startup path does not build its HTTP clients in one place: the model catalog
    fetch goes through ``requests``/``urllib3``, sync LLM and OAuth clients through
    httpcore, plugins through ``urllib``/``http.client``. All of them funnel their TCP
    connect into ``socket.create_connection`` (``http.client`` re-reads it per connection;
    httpcore looks it up at call time) or into urllib3's own serial copy in
    ``urllib3.util.connection``. The stock implementations walk the ``getaddrinfo``
    results serially — on a network whose advertised IPv6 route is blackholed, each AAAA
    record burns the full connect timeout before IPv4 answers. Idempotent, best-effort.
    """
    if getattr(socket.create_connection, "_hermes_happy_eyeballs", False):
        return

    def _socket_racer(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, *, all_errors=False):
        # Stock create_connection leaves the sentinel alone, so the socket keeps the
        # process default from socket.setdefaulttimeout(); the racer re-applies the
        # timeout on the winner, so it must resolve the sentinel the same way.
        effective = socket.getdefaulttimeout() if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout
        # OSError = every candidate failed (identical to the serial original); anything else is a
        # racer bug and must surface rather than silently fall back to the serial stall.
        return _happy_eyeballs_create_connection(address, effective, source_address=source_address)

    _socket_racer._hermes_happy_eyeballs = True  # type: ignore[attr-defined]
    socket_mod: Any = socket
    socket_mod.create_connection = _socket_racer

    urllib3_connection = sys.modules.get(_URLLIB3_CONNECTION_MODULE)
    if urllib3_connection is not None:
        _patch_urllib3_create_connection(urllib3_connection)
    elif not any(isinstance(finder, _Urllib3ConnectionPatcher) for finder in sys.meta_path):
        sys.meta_path.insert(0, _Urllib3ConnectionPatcher())


def apply_windows_utf8_bootstrap() -> bool:
    """Apply the Windows UTF-8 bootstrap once; True only when it was applied this call."""
    global _bootstrap_applied

    if not _IS_WINDOWS or _bootstrap_applied:
        return False

    # setdefault() so a user can opt out with PYTHONUTF8=0 / PYTHONIOENCODING=...
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")

    # os.environ changes don't rebind streams bound at interpreter startup, so
    # reconfigure them in-process. errors="replace" keeps a non-UTF-8 legacy
    # pipe on stdin from crashing us (U+FFFD instead of an exception).
    # Non-TextIOWrapper streams (BytesIO in tests, embedded hosts) have no
    # reconfigure(): skip — the env-var fix for children is the bigger win.
    for stream_name in ("stdout", "stderr", "stdin"):
        reconfigure = getattr(getattr(sys, stream_name, None), "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass  # closed, or replaced with something non-reconfigurable

    _bootstrap_applied = True
    return True


_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004


def enable_windows_vt(streams=None) -> bool:
    """Opt the console behind stdout/stderr in to ANSI escape processing.

    ``hermes_cli.colors`` and the skins emit raw SGR codes whenever stdout is a TTY. A
    conhost console (PowerShell 5.1, cmd.exe, the installer's ``hermes setup``) prints
    them as ``←[35m`` until the output handle has ENABLE_VIRTUAL_TERMINAL_PROCESSING, and
    shells hand native children a console with it off. The mode belongs to the console
    buffer, so setting it here also covers the relaunched child. Handles that are not a
    console (pipes, files, NUL, a windowless pythonw) fail GetConsoleMode and are left
    alone. A console that refuses VT (pre-Windows 10) gets NO_COLOR instead, which
    ``should_use_color`` and rich honour, so it shows plain text rather than garbage.
    Returns False only in that fallback case.
    """
    if not _IS_WINDOWS:
        return True
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    enabled = True
    for stream in (sys.stdout, sys.stderr) if streams is None else streams:
        try:
            handle = msvcrt.get_osfhandle(stream.fileno())
        except (AttributeError, OSError, ValueError):
            continue  # no fd (None under pythonw, StringIO in embedders)
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            continue
        if mode.value & _ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            continue
        if not kernel32.SetConsoleMode(handle, mode.value | _ENABLE_VIRTUAL_TERMINAL_PROCESSING):
            enabled = False
    if not enabled:
        os.environ.setdefault("NO_COLOR", "1")
    return enabled

_NO_CWD_EXE_SEARCH_VAR = "NoDefaultCurrentDirectoryInExePath"
# Re-import safe: a wrapped ``which`` carries the original so the module never wraps itself.
_stdlib_which = getattr(shutil.which, "_hermes_stdlib_which", shutil.which)


def _which_skipping_cwd(cmd, mode=os.F_OK | os.X_OK, path=None):
    """``shutil.which`` for Windows Python < 3.12, minus the implicit current-directory entry.

    Python 3.11 always searches the cwd first; 3.12+ skips it when the switch is set. Only
    that decision changes: an explicit ``.`` or empty ``PATH`` entry, a directory-qualified
    name, bytes, and a mode without ``X_OK`` behave as in 3.11's own ``which`` (which lacks
    3.12's other PATHEXT changes).
    """
    hit = _stdlib_which(cmd, mode, path)
    if hit is None or not mode & os.X_OK or os.path.dirname(cmd):
        return hit
    as_bytes = isinstance(cmd, bytes)
    curdir, sep = (os.fsencode(os.curdir), os.fsencode(os.pathsep)) if as_bytes else (os.curdir, os.pathsep)
    path = os.environ.get("PATH", os.defpath) if path is None else path
    # A bytes name always comes with bytes curdir, sep and entries; ty cannot follow that pairing.
    entries = (os.fsencode(path) if as_bytes else os.fsdecode(path)).split(sep)  # ty: ignore[invalid-argument-type, no-matching-overload]
    names = _which_names(cmd)
    # 3.11 searches a prepended "." first, so the hit is that implicit entry's exactly when it is
    # one of the names joined to "."; a literal "." on PATH is listed, and nothing is prepended.
    if curdir in entries or hit not in [os.path.join(curdir, name) for name in names]:
        return hit
    # Walk PATH in order. A trailing "." stops 3.11's prepend and is searched after the entry, so
    # a hit is the entry's exactly when it is one of the entry's own candidates.
    for entry in entries:
        hit = _stdlib_which(cmd, mode, entry + sep + curdir)  # ty: ignore[unsupported-operator]
        if hit in [os.path.join(entry, name) for name in names]:
            return hit
    return None


def _which_names(cmd):
    """The names Python 3.11's Windows ``which`` tries in each directory, in order."""
    default = shutil._WIN_DEFAULT_PATHEXT  # ty: ignore[missing-attribute]  # private; the 3.11 which reads it
    exts = [ext for ext in (os.getenv("PATHEXT") or default).split(os.pathsep) if ext]
    if isinstance(cmd, bytes):
        exts = [os.fsencode(ext) for ext in exts]
    if any(cmd.lower().endswith(ext.lower()) for ext in exts):
        return [cmd]
    return [cmd + ext for ext in exts]


def disable_cwd_executable_search() -> bool:
    """Windows: stop bare program names resolving through the current directory.

    ``CreateProcess`` and ``cmd.exe`` look for a bare name (``git``, ``rg``, ``node``,
    ``powershell``) in the parent's cwd BEFORE ``PATH`` unless this variable exists in
    the process environment (its value is irrelevant — Microsoft's documented switch,
    ``NeedCurrentDirectoryForExePath``). The agent's cwd is the repo it works in, which
    anyone who can commit to that repo controls, so a planted ``git.exe`` at its root would
    run as the user on the next ``git status``. It removes only the implicit cwd lookup
    (explicit paths and ``PATH`` entries are unchanged) and is deliberately left in child
    environments; cmd.exe, libuv/Node and Go read it too. ``shutil.which`` honors it from 3.12
    (via ``NeedCurrentDirectoryForExePath``); 3.11 gets the wrapper above.
    True only when applied.
    """
    if not _IS_WINDOWS:
        return False
    os.environ.setdefault(_NO_CWD_EXE_SEARCH_VAR, "1")
    if sys.version_info < (3, 12) and shutil.which is _stdlib_which:
        _which_skipping_cwd._hermes_stdlib_which = _stdlib_which  # type: ignore[attr-defined]
        shutil.which = _which_skipping_cwd
    return True


def suppress_platform_ver_console() -> None:
    """Stub ``platform._syscmd_ver`` on Windows — decode-crash + console-flash guard.

    ``platform.win32_ver()`` (reached via ``platform.platform()``, which the OpenAI SDK
    calls) shells out ``cmd /c ver`` with ``shell=True`` and no ``CREATE_NO_WINDOW``: a
    windowless parent (pythonw gateway, slash/kanban workers) flashes a console per call,
    and Python 3.11.0/3.11.1 (no ``encoding="locale"`` fix) strict-utf-8-decodes the OEM
    code page output under PEP 540 mode and raises (#69413). Returning the inputs makes
    ``win32_ver()`` fall back to ``sys.getwindowsversion()`` — same data, no subprocess.
    Mirrors ``hermes_cli._subprocess_compat.suppress_platform_ver_console`` for callers
    that never import ``hermes_cli.main``; double application is harmless.
    """
    if not _IS_WINDOWS:
        return
    try:
        import platform

        if hasattr(platform, "_syscmd_ver"):
            def _quiet_syscmd_ver(system="", release="", version="",
                                  supported_platforms=("win32", "win16", "dos")):
                return system, release, version

            platform._syscmd_ver = _quiet_syscmd_ver
    except Exception:
        pass  # hardening only — never break an entry point


_WINDOWS_VERSION_KEY = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
_WINDOWS_MACHINE_ENV_KEY = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
_WMI_ARCHITECTURE = {"x86": "0", "AMD64": "9", "ARM64": "12"}


def _os_answers(windows: Any, registry: dict) -> dict[str, str]:
    """The WMI ``OS`` fields from ``sys.getwindowsversion()`` and the registry's version key.

    The registry names the installed build. ``windows`` can be behind it: a program without a compatibility
    manifest sees an old version, and kernel32.dll keeps its number through feature updates.
    """
    seen = [tuple(windows[:3]), tuple(windows.platform_version or ())]
    with contextlib.suppress(KeyError, ValueError):  # before Windows 10 there is no major number
        seen.append((int(registry["CurrentMajorVersionNumber"]), int(registry["CurrentMinorVersionNumber"]),
                     int(registry["CurrentBuildNumber"])))
    return {"Version": ".".join(map(str, max(seen))),
            "ProductType": str(windows.product_type),
            "BuildType": registry.get("CurrentType") or "Multiprocessor Free",
            "ServicePackMajorVersion": str(windows.service_pack_major),
            "ServicePackMinorVersion": str(windows.service_pack_minor)}


def _registry_values(path: str, *names: str) -> dict:
    winreg: Any = importlib.import_module("winreg")
    found = {}
    # The 64-bit view: the copy a 32-bit program sees can miss a feature update.
    access = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
    with winreg.OpenKeyEx(winreg.HKEY_LOCAL_MACHINE, path, 0, access) as key:
        for name in names:
            with contextlib.suppress(FileNotFoundError):
                found[name] = winreg.QueryValueEx(key, name)[0]
    return found


def _platform_answer(table: str, *keys: str) -> tuple:
    """What ``platform`` asks WMI, from calls that stay inside this process and import nothing of Hermes."""
    if table == "CPU" and keys == ("Architecture",):
        # The computer's own processor, also for an x64 or 32-bit Python on ARM.
        machine = _registry_values(_WINDOWS_MACHINE_ENV_KEY, "PROCESSOR_ARCHITECTURE")["PROCESSOR_ARCHITECTURE"]
        return (_WMI_ARCHITECTURE[machine],)
    if table != "OS":
        raise OSError(f"{table} {keys} needs WMI")
    windows: Any = getattr(sys, "getwindowsversion")()  # noqa: B009 -- typed for Windows only
    answers = _os_answers(windows, _registry_values(_WINDOWS_VERSION_KEY, "CurrentMajorVersionNumber",
                                                    "CurrentMinorVersionNumber", "CurrentBuildNumber", "CurrentType"))
    return tuple(answers[key] for key in keys)


def answer_platform_without_wmi() -> None:
    """Keep ``platform.uname()`` and everything built on it off WMI on Windows (#177122).

    Since Python 3.12 ``platform.system()``, ``machine()`` and ``win32_ver()`` ask the WMI service, which takes
    seconds on a computer where it is damaged, in every process. Libraries ask too (truststore at import), so
    this is done once here. A question not answered here raises ``OSError``: ``platform``'s own fallback.
    """
    if not _IS_WINDOWS:
        return
    import platform

    if hasattr(platform, "_wmi_query"):
        def _without_wmi(table, *keys):
            try:
                return _platform_answer(table, *keys)
            except Exception as exc:
                raise OSError("not supported") from exc

        platform._wmi_query = _without_wmi


def _glibc_frees_environ() -> bool:
    """True on glibc < 2.41, whose ``setenv`` of a NEW name reallocs the ``environ`` array
    and frees the old one (2.41+ never frees it, so a concurrent ``getenv`` stays safe)."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc, _, version = (os.confstr("CS_GNU_LIBC_VERSION") or "").partition(" ")
        return libc == "glibc" and tuple(int(p) for p in version.split(".")[:2]) < (2, 41)
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def install_never_free_environ() -> None:
    """Make ``os.environ`` writes safe against native ``getenv`` in other threads.

    On glibc < 2.41 adding a name reallocs ``environ`` and frees the old array while a
    thread that dropped the GIL (``getaddrinfo``, OpenSSL's ``SSL_CERT_FILE`` lookup) may
    still be walking it; the freed slots hold tcache pointers, so the walk segfaults the
    whole process. Hermes writes new names at runtime from many places (``session.create``
    turns on gateway prompts, the agent build sets ``HERMES_SESSION_ID``) while background
    threads fetch catalogs, so the tui_gateway died with SIGSEGV. This is glibc 2.41's own
    fix: entry strings are cached per ``NAME=value`` and never freed; a new name is
    appended in place to an array with spare room, and only a full array is replaced by
    a bigger one, the old one kept forever. Set/del churn of the same names therefore
    allocates nothing after the first cycle.

    Residual: a NEW-name ``setenv`` from native code (a C or Rust extension, not
    ``os.environ``) bypasses the lock and still reallocs glibc's own last array, so a
    ``getenv`` that started walking that array before our swap can still fault. None of
    the gateway's crash paths do this.
    """
    if getattr(os.putenv, "_hermes_never_free_environ", False) or not _glibc_frees_environ():
        return
    import _thread
    import ctypes

    try:
        libc = ctypes.CDLL(None)
        environ = ctypes.c_void_p.in_dll(libc, "environ")
        getenv = libc.getenv
    except (AttributeError, OSError, ValueError):
        return
    getenv.restype, getenv.argtypes = ctypes.c_void_p, [ctypes.c_char_p]
    real_putenv, real_unsetenv = os.putenv, os.unsetenv
    # Two unserialized writers both copy the live array and the later publish drops the
    # other's new name or undoes its replacement. Reentrant: audit hooks run inside it.
    lock = _thread.RLock()
    # A fork while another thread holds the lock would leave it held forever in the child.
    os.register_at_fork(before=lock.acquire, after_in_parent=lock.release, after_in_child=lock.release)
    lines: dict[bytes, ctypes.Array] = {}  # b"NAME=value" -> its C string (glibc's known_values)
    arrays: list[tuple[ctypes.Array, int]] = []  # every array we published + its address; only the last grows
    gen = [0]  # bumped by every publish, so a nested write inside an audited call forces a redo

    def _putenv(key, value) -> None:
        name, val = os.fsencode(key), os.fsencode(value)
        if not name or b"=" in name or b"\0" in name + val:
            real_putenv(key, value)  # the usual OSError/ValueError
            return
        sys.audit("os.putenv", name, val)
        prefix = name + b"="
        with lock:
            if (line := lines.get(prefix + val)) is None:
                line = lines[prefix + val] = ctypes.create_string_buffer(prefix + val)
            entry = ctypes.addressof(line)
            # create_string_buffer/addressof above are audited and a hook may write os.environ
            # re-entrantly (RLock): redo the read if any write was published before ours. The loop
            # itself makes no audited call, so a hook that writes on every event cannot spin it.
            while True:
                start = gen[0]
                # getenv returns a pointer just past "NAME=" inside the matching entry, so the
                # walk compares pointers instead of reading every string.
                found = getenv(name)
                target = found - len(prefix) if found else None
                live = ctypes.cast(environ.value, ctypes.POINTER(ctypes.c_void_p)) if environ.value else None
                n, hit = 0, False
                while live and (current := live[n]):
                    if current == target:
                        hit = True
                        break
                    n += 1
                own, own_addr = arrays[-1] if arrays else (None, None)
                grow = not hit and not (own is not None and environ.value == own_addr and n + 2 <= len(own))
                if grow:
                    fresh = (ctypes.c_void_p * max(2 * (n + 2), 64))(*(live[:n] if live else ()), entry)
                    fresh_addr = ctypes.cast(fresh, ctypes.c_void_p).value  # unaudited, unlike addressof
                if gen[0] == start:
                    break
            # No audited call from here on. Plain aligned stores: a concurrent walker sees them in
            # order on x86-64 (TSO). aarch64 may reorder them, which is theoretical there and
            # matches glibc < 2.41's own plain-store publish; Python has no cheap portable fence.
            gen[0] += 1
            if hit and live is not None:
                live[n] = entry  # replace in place, as glibc does
            elif not grow and own is not None:
                own[n + 1] = None  # terminator first, so a walker never runs past the new entry
                own[n] = entry
            else:
                arrays.append((fresh, fresh_addr))
                environ.value = fresh_addr

    def _unsetenv(key) -> None:
        with lock:  # glibc shifts the entries of the live array (ours included) in place
            real_unsetenv(key)
            gen[0] += 1

    _putenv._hermes_never_free_environ = True  # type: ignore[attr-defined]
    _unsetenv._hermes_never_free_environ = True  # type: ignore[attr-defined]
    os_mod: Any = os
    os_mod.putenv, os_mod.unsetenv = _putenv, _unsetenv


def _drop_zipapp_launcher_from_sys_path() -> None:
    """Keep a Windows distlib ``.exe`` zipapp launcher off ``sys.path``.

    distlib's ``t64.exe`` runs ``python.exe -I <path>\\hermes.exe``, so
    CPython adds ``hermes.exe`` to ``sys.path`` as a zip archive. The first
    ``importlib.metadata`` scan (e.g. ``load_post_move_modules`` during
    ``hermes update``) then opens ``hermes.exe`` as a ``ZipFile`` inside
    ``FastPath.__new__``'s unbounded LRU cache — holding a handle without
    ``FILE_SHARE_DELETE`` until the process exits and blocking every in-place
    launcher replacement (``WinError 32``), even ``.deleteme`` renames. The
    zipapp contains only ``__main__.py`` (already executing); nothing imports
    packages or distribution metadata from it.
    """
    loader = getattr(sys.modules.get("__main__"), "__loader__", None)
    archive = getattr(loader, "archive", None)
    if not isinstance(archive, str) or not archive.lower().endswith(".exe"):
        return
    target = os.path.normcase(os.path.abspath(archive))
    removed: list[str] = []
    kept: list[str] = []
    for entry in sys.path:
        if not entry:
            kept.append(entry)
            continue
        same = os.path.normcase(os.path.abspath(entry)) == target
        if not same:
            try:
                same = os.path.samefile(entry, archive)
            except OSError:
                same = False
        if same:
            removed.append(entry)
        else:
            kept.append(entry)
    if not removed:
        return
    sys.path[:] = kept
    for entry in removed:
        sys.path_importer_cache.pop(entry, None)
    sys.path_importer_cache.pop(archive, None)


def harden_import_path(src_root: str | None = None) -> None:
    """Stop a package in the current directory from shadowing Hermes modules.

    Hermes ships top-level modules with common names (``utils``, ``proxy``, ``ui``); a
    project with its own ``utils/`` launched from its directory would win the import.
    The cwd reaches ``sys.path`` as ``""``/``"."`` (script/``-m`` launches) AND as an
    absolute path (venv activation, PYTHONPATH), so both are handled: relative forms are
    dropped and the Hermes root is *relocated* to the front, not merely inserted when
    absent. ``src_root`` defaults to this module's directory (the repo root for every
    shipped entry point), never an inherited ``HERMES_PYTHON_SRC_ROOT``: a checkout's dev
    shell exports that, and an install started from it would import the checkout's code.
    """
    _drop_zipapp_launcher_from_sys_path()
    root = src_root or os.path.dirname(os.path.abspath(__file__))

    sys.path[:] = [p for p in sys.path if p not in ("", ".")]

    root_abs = os.path.abspath(root)
    sys.path[:] = [p for p in sys.path if os.path.abspath(p) != root_abs]
    sys.path.insert(0, root)


def export_scratch_tmp_env() -> None:
    """Point ``TMPDIR``/``TMP``/``TEMP`` at ``HERMES_HOME/cache/scratch`` unless the user set them.

    System temp is tmpfs on most Linux hosts and containers; Hermes' browser profiles, PTY
    probes and every ``tempfile`` default a child script makes would eat RAM there. Runs at
    import so every entry point and every child they spawn inherits it; ``hermes_cli.main``
    re-runs it after ``--profile`` re-homes the process. Never raises.
    """
    try:
        from hermes_constants import export_scratch_tmp_env as _export
        _export()
    except Exception:
        pass  # a missing/unwritable home just leaves the system temp dir in place


# Apply on import — entry points just need ``import hermes_bootstrap``
# (or ``from hermes_bootstrap import apply_windows_utf8_bootstrap``) at
# the very top of their module, before importing anything else.  The
# import side effect does the right thing.
apply_windows_utf8_bootstrap()
enable_windows_vt()

disable_cwd_executable_search()
suppress_platform_ver_console()
answer_platform_without_wmi()
install_never_free_environ()

# Every entry point imports this module before its dependency graph.
from pathlib import Path

_root = Path(__file__).resolve().parent
try:
    os.getcwd()
except FileNotFoundError:
    # Reaped workspaces leave children in a deleted cwd. PM resolves relative
    # import paths before the CLI's guards, so recover before any PM work.
    os.chdir(_root)


def _legacy_post_swap_invocation(argv: list[str]) -> tuple[Path, list[str]] | None:
    """Recognize the exact fresh-checkout command emitted by shipped updaters."""
    if not argv or argv[0] != "update":
        return None
    try:
        marker = argv.index("--post-swap", 1)
    except ValueError:
        return None
    if marker + 2 != len(argv):
        return None
    return Path(argv[marker + 1]), argv[1:marker]


# Everything below imports Hermes packages, so the root goes on sys.path first. A venv
# editable-installed from a pre-PM tree maps only the top-level packages it knew then:
# without this, ``pm`` is unimportable and the launch silently skips PM adoption.
harden_import_path(str(_root))


def _settle_interrupted_update() -> None:
    """Put back the tree a killed ``hermes update`` left half-moved, before PM, launch preparation or
    any Hermes package imports from it (``hermes_cli._early_recovery``; ``hermes_cli.main`` repeats the
    call for entries that never reach this module). A killed ZIP swap can leave ``hermes_cli/`` itself
    moved aside: the journal-driven restore then runs from that moved-aside copy, the code that wrote
    the journal. Root files are never absent mid-swap (``update_cmd_zip._commit_staged_replacements``)."""
    try:
        from hermes_cli import _early_recovery as recovery
    except ImportError:
        moved_aside = _root / "hermes_cli.hermes-update-old" / "_early_recovery.py"
        if not (_root / ".hermes-update-zip-swap").is_file() or not moved_aside.is_file():
            return  # not a torn update: the imports below report the real damage
        import types

        # The moved-aside directory stands in as ``hermes_cli`` (its ``__init__`` not run), so the
        # repair's own ``from hermes_cli import update_lock`` finds the custody code beside it:
        # without that the restore refuses to repair unguarded. Dropped again unless it relaunches.
        package = types.ModuleType("hermes_cli")
        package.__path__ = [str(moved_aside.parent), str(_root / "hermes_cli")]
        sys.modules["hermes_cli"] = package
        try:
            from hermes_cli import _early_recovery as recovery

            if recovery.restore_interrupted_pull(_root):
                recovery.relaunch_after_restore()
        finally:
            # Same atomic-snapshot eviction as plugins_loader._evict_modules: a comprehension
            # walks the live dict and can race a concurrent import (#132259).
            for name in list(sys.modules):
                if name == "hermes_cli" or name.startswith("hermes_cli."):
                    sys.modules.pop(name, None)
        return
    if recovery.restore_interrupted_pull(_root):
        recovery.relaunch_after_restore()


_settle_interrupted_update()

# After the repair above: a merge killed while writing hermes_agent/ must not keep the repair from running.
from hermes_agent.compat import install as _install_compat

_install_compat()


def _pin_launcher_home() -> None:
    """A minted launcher (``hermes_cli._launchers``) pins ``HERMES_HOME`` to the install's default
    root. That needs ``hermes_constants`` from the checkout, so the launcher asks for it here, after
    the repair above: a merge killed while writing ``hermes_constants.py`` must not keep the repair
    from ever running. The flag name is ``_launchers.PIN_DEFAULT_HOME_FLAG``."""
    if getattr(sys, "_hermes_pin_default_home", False) and not os.environ.get("HERMES_HOME"):
        from hermes_constants import get_default_hermes_root

        os.environ["HERMES_HOME"] = str(get_default_hermes_root())


_pin_launcher_home()

_legacy_post_swap = _legacy_post_swap_invocation(sys.argv[1:])
if _legacy_post_swap is not None:
    # This continuation exists precisely because the replacement tree may not
    # run under the old release's dependency graph. Take it over before PM
    # activation, launch preparation, or argparse imports any of that graph.
    from hermes_cli.update_handoff import _continue_legacy_post_swap

    _handoff_path, _argv_tail = _legacy_post_swap
    raise SystemExit(_continue_legacy_post_swap(_handoff_path, argv_tail=_argv_tail))


class RelaunchExit(SystemExit):
    """Exit carrying a relaunched child's status: that child already produced this run's output,
    so callers that report their own boot failures (the Bot Chat delivery runner) must not."""
    relaunched = True


from pm.environments import activate_dependencies, install_key, install_state_permission_message
from hermes_cli._early_recovery import recover_if_needed

from hermes_cli._parser import command_argv


def _dependency_home_behind_sudo() -> Path | None:
    """The home whose dependencies a root process started by another account's ``sudo`` runs on.

    sudo drops ``HERMES_HOME`` and sets ``HOME=/root``, where nothing is installed for this checkout,
    so ``sudo hermes gateway ...`` died before it reached its command (#170320). The interpreter still
    tells: launchers run ``<home>/tools/<python>``. That home wins over an environment root built for
    itself, which no update of this install refreshes. ``None`` for a home the caller named.
    """
    from hermes_constants import _get_platform_default_hermes_home, get_default_hermes_root, sudo_invoker_default_home

    own = get_default_hermes_root()
    if sudo_invoker_default_home() is None or own != _get_platform_default_hermes_home():
        return None
    facts = Path("installs", install_key(_root), "facts.json")
    return next((store.parent for store in Path(sys.executable).parents
                 if store.name == "tools" and store.parent != own and (store.parent / facts).is_file()), None)


def _activate_borrowed_dependencies(home: Path) -> None:
    """Load *home*'s committed dependencies and nothing else of it: this process keeps its own home, so
    root writes no config, plugins or logs into the user's. Syncs and repairs stay the owner's too, and
    so does the bytecode cache: the owner cannot delete a tree holding root's ``__pycache__``."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(home)  # health: allow HX016 -- runs before agent.* can be imported; reset below
    sys.dont_write_bytecode = True
    try:
        activate_dependencies(_root, borrowed=True)
    finally:
        reset_hermes_home_override(token)


# Repair needs only stdlib. Do not activate the damaged tree to reach it.
_pm_repair = command_argv(sys.argv[1:])[:2] == ["pm", "repair"]
if not _pm_repair:
    from hermes_cli.venv_sync import prepare_launch, relaunch_command

    _borrowed_home = _dependency_home_behind_sudo()
    try:
        _launch_python = prepare_launch(_root, sys.argv[1:]) if _borrowed_home is None else None
        if _launch_python is not None:
            _main_spec = getattr(sys.modules.get("__main__"), "__spec__", None)
            _command = relaunch_command(
                _launch_python, _root, sys.argv, sys.orig_argv,
                getattr(_main_spec, "name", None),
            )
            if os.name == "nt":
                # Not a bare subprocess.call: the child must keep the launcher's job (see helper).
                from hermes_cli.update_lock import call_relaunched

                raise RelaunchExit(call_relaunched(_command))
            os.execv(str(_launch_python), _command)
    except Exception as exc:
        if isinstance(exc, PermissionError) and (message := install_state_permission_message(_root, exc)):
            print(f"hermes: {message}", file=sys.stderr)
            raise SystemExit(1) from None
        # Degrade, never brick the CLI: the previous dependency generation is still selected
        # (a failed sync commits nothing), so an offline or half-finished update leaves a
        # usable Hermes plus a warning. Activation below is the real gate — a tree whose
        # dependencies cannot load still exits with the repair remedy.
        print(f"hermes: source-update completion failed: {exc}; "
              "running with the previous dependencies — run `hermes update` to finish it",
              file=sys.stderr)
    try:
        if _borrowed_home is not None:
            _activate_borrowed_dependencies(_borrowed_home)
        else:
            recover_if_needed(_root)
            activate_dependencies(_root)
    except (RuntimeError, OSError) as exc:
        if isinstance(exc, PermissionError) and (message := install_state_permission_message(_root, exc)):
            print(f"hermes: {message}", file=sys.stderr)
            raise SystemExit(1) from None
        if command_argv(sys.argv[1:])[:1] != ["pm"]:
            from hermes_cli.venv_sync import unbootable_launch_exit_code

            print(f"hermes: {exc}; run `hermes pm repair`", file=sys.stderr)
            raise SystemExit(unbootable_launch_exit_code(_root)) from None
install_happy_eyeballs_socket_connect()
export_scratch_tmp_env()
