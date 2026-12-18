"""Reusable 4-state Singleflight Stale-While-Revalidate (SWR) cache for synchronous routes.

Implements the bounded 4-state concurrency machine (``EMPTY``, ``COMPUTING_COLD``, ``FRESH``,
``STALE_REFRESHING``) on a bounded ``ThreadPoolExecutor`` with strict ``no-replacement-while-running``
per-key worker ownership, cooperative cancellation, ContextVar propagation, LRU eviction, defensive
deep copies, and deterministic clock sampling.
"""

from __future__ import annotations

import atexit
import concurrent.futures
import contextvars
import copy
import logging
import threading
import time
import weakref
from collections import OrderedDict
from typing import Any, Callable, Generic, Hashable, Literal, Optional, TypeVar

T = TypeVar("T")
CacheState = Literal["EMPTY", "COMPUTING_COLD", "FRESH", "STALE_REFRESHING"]

_log = logging.getLogger(__name__)

# Captured at import time so ``Condition.wait`` wall-time countdowns never stall when tests patch
# ``time.monotonic`` to a static value for deterministic TTL assertions.
_WALL_MONOTONIC = time.monotonic


def _default_cold_timeout_error() -> Exception:
    return TimeoutError("SWR cold computation timed out")


def _try_deepcopy(value: T, cache_name: str) -> tuple[bool, T]:
    try:
        return True, copy.deepcopy(value)
    except (TypeError, copy.Error):
        _log.exception("SWR cache %r response could not be deep-copied", cache_name)
        return False, value


class _SWREntry(Generic[T]):
    __slots__ = (
        "cancel_event",
        "cond",
        "error_gen",
        "gen",
        "has_transient",
        "has_value",
        "in_flight",
        "key",
        "last_error",
        "lock",
        "state",
        "transient_gen",
        "transient_result",
        "ts",
        "value",
        "worker_gen",
    )

    def __init__(self, key: Hashable) -> None:
        self.key = key
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.state: CacheState = "EMPTY"
        self.gen: int = 0
        self.worker_gen: int = 0
        self.ts: float = 0.0
        self.has_value: bool = False
        self.value: Optional[T] = None
        self.in_flight: Optional[concurrent.futures.Future] = None
        self.cancel_event: threading.Event = threading.Event()
        self.error_gen: int = -1
        self.last_error: Optional[BaseException] = None
        self.transient_gen: int = -1
        self.has_transient: bool = False
        self.transient_result: Optional[T] = None


def _atexit_shutdown(ref: weakref.ReferenceType[SingleflightSWRCache[Any]]) -> None:
    inst = ref()
    if inst is not None:
        inst.shutdown(wait=False)


class SingleflightSWRCache(Generic[T]):
    """Per-key 4-state singleflight SWR cache backed by a bounded worker pool."""

    def __init__(
        self,
        *,
        name: str,
        ttl_s: float = 5.0,
        cold_timeout_s: float = 10.0,
        swr_soft_deadline_s: float = 2.0,
        max_stale_s: float = 30.0,
        max_entries: int = 32,
        max_workers: int = 2,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.name = name
        self._ttl_s = float(ttl_s)
        self._cold_timeout_s = float(cold_timeout_s)
        self._swr_soft_deadline_s = float(swr_soft_deadline_s)
        self._max_stale_s = float(max_stale_s)
        self._max_entries = max(1, int(max_entries))
        self._max_workers = max(1, int(max_workers))
        self._clock: Callable[[], float] = clock if clock is not None else (lambda: time.monotonic())
        self._table_lock = threading.Lock()
        self._entries: OrderedDict[Hashable, _SWREntry[T]] = OrderedDict()
        self._executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        atexit.register(_atexit_shutdown, weakref.ref(self))

    def _get_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        with self._table_lock:
            if self._executor is None or getattr(self._executor, "_shutdown", False):
                self._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix=f"swr-{self.name}",
                )
            return self._executor

    def _submit_with_context(self, *args: Any) -> concurrent.futures.Future:
        ctx = contextvars.copy_context()
        return self._get_executor().submit(ctx.run, *args)

    def _get_entry(self, key: Hashable) -> _SWREntry[T]:
        with self._table_lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                return entry
            entry = _SWREntry(key)
            self._entries[key] = entry
            self._evict_lru_locked(preserve_key=key)
            return entry

    def _touch_lru(self, key: Hashable) -> None:
        with self._table_lock:
            if key in self._entries:
                self._entries.move_to_end(key)

    def _evict_lru_locked(self, *, preserve_key: Hashable) -> None:
        if len(self._entries) <= self._max_entries:
            return
        victims: list[Hashable] = []
        needed = len(self._entries) - self._max_entries
        for k, candidate in self._entries.items():
            if k == preserve_key:
                continue
            if candidate.in_flight is None:
                victims.append(k)
                if len(victims) >= needed:
                    break
        if len(victims) < needed:
            for k in self._entries:
                if k != preserve_key and k not in victims:
                    victims.append(k)
                    if len(victims) >= needed:
                        break
        for k in victims:
            removed = self._entries.pop(k, None)
            if removed is not None:
                removed.cancel_event.set()

    def _store_worker_outcome(
        self,
        entry: _SWREntry[T],
        run_gen: int,
        cancel_event: threading.Event,
        result: T,
        should_cache: Callable[[T], bool],
        was_stale_refresh: bool,
    ) -> None:
        cacheable = bool(should_cache(result))
        stored: Optional[T] = None
        if cacheable:
            copied_ok, copied_val = _try_deepcopy(result, self.name)
            if copied_ok:
                stored = copied_val
            else:
                cacheable = False
        if cacheable:
            store_ts = self._clock()
            with entry.lock:
                if entry.gen == run_gen and not cancel_event.is_set():
                    entry.value = stored
                    entry.has_value = True
                    entry.ts = store_ts
                    entry.state = "FRESH"
                    entry.transient_result = stored
                    entry.has_transient = True
                    entry.transient_gen = run_gen
                    entry.last_error = None
                    entry.error_gen = -1
            return

        with entry.lock:
            if entry.gen != run_gen:
                return
            if was_stale_refresh and entry.has_value:
                entry.state = "FRESH"
                entry.last_error = None
            else:
                entry.value = None
                entry.has_value = False
                entry.ts = 0.0
                entry.state = "EMPTY"
                entry.transient_result = result
                entry.has_transient = True
                entry.transient_gen = run_gen
                entry.last_error = None
                entry.error_gen = -1

    def _run_worker(
        self,
        entry: _SWREntry[T],
        run_gen: int,
        cancel_event: threading.Event,
        compute: Callable[[threading.Event], T],
        should_cache: Callable[[T], bool],
        was_stale_refresh: bool,
    ) -> None:
        try:
            if cancel_event.is_set():
                return
            result = compute(cancel_event)
            if cancel_event.is_set():
                return
            self._store_worker_outcome(
                entry, run_gen, cancel_event, result, should_cache, was_stale_refresh
            )
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            with entry.lock:
                if entry.gen == run_gen:
                    if was_stale_refresh and entry.has_value:
                        entry.state = "FRESH"
                        entry.last_error = None
                        entry.error_gen = -1
                    else:
                        entry.value = None
                        entry.has_value = False
                        entry.ts = 0.0
                        entry.state = "EMPTY"
                        entry.last_error = exc
                        entry.error_gen = run_gen
        finally:
            with entry.lock:
                if entry.gen == run_gen and cancel_event.is_set():
                    entry.state = "FRESH" if entry.has_value else "EMPTY"
                entry.in_flight = None
                entry.cond.notify_all()

    def _serve_stale_locked(
        self,
        entry: _SWREntry[T],
        compute: Callable[[threading.Event], T],
        should_cache: Callable[[T], bool],
        soft_deadline_s: float,
        max_stale_s: float,
    ) -> tuple[bool, Optional[T], float]:
        if entry.in_flight is None:
            entry.state = "STALE_REFRESHING"
            entry.gen += 1
            run_gen = entry.gen
            entry.worker_gen = run_gen
            entry.cancel_event = threading.Event()
            entry.last_error = None
            entry.error_gen = -1
            entry.has_transient = False
            entry.transient_gen = -1
            entry.in_flight = self._submit_with_context(
                self._run_worker,
                entry,
                run_gen,
                entry.cancel_event,
                compute,
                should_cache,
                True,
            )
        soft_deadline = _WALL_MONOTONIC() + soft_deadline_s
        while entry.state == "STALE_REFRESHING" and entry.in_flight is not None:
            rem = soft_deadline - _WALL_MONOTONIC()
            if rem <= 0:
                break
            entry.cond.wait(timeout=rem)
        post_now = self._clock()
        if entry.has_value and (post_now - entry.ts) <= max_stale_s:
            return True, copy.deepcopy(entry.value), entry.ts
        entry.value = None
        entry.has_value = False
        entry.ts = 0.0
        if entry.in_flight is None:
            entry.state = "EMPTY"
        elif entry.state == "STALE_REFRESHING" and entry.worker_gen == entry.gen:
            entry.state = "COMPUTING_COLD"
        return False, None, 0.0

    def _wait_cold_generation_locked(
        self,
        entry: _SWREntry[T],
        wait_gen: int,
        cold_deadline: float,
        cold_timeout_error: Callable[[], Exception],
    ) -> None:
        while (
            entry.gen == wait_gen
            and entry.state == "COMPUTING_COLD"
            and entry.in_flight is not None
        ):
            rem = cold_deadline - _WALL_MONOTONIC()
            if rem <= 0:
                entry.gen += 1
                entry.state = "EMPTY"
                entry.value = None
                entry.has_value = False
                entry.ts = 0.0
                entry.cancel_event.set()
                if entry.in_flight is not None and entry.in_flight.cancel():
                    entry.in_flight = None
                entry.cond.notify_all()
                raise cold_timeout_error()
            entry.cond.wait(timeout=rem)

    def _compute_cold(
        self,
        entry: _SWREntry[T],
        compute: Callable[[threading.Event], T],
        should_cache: Callable[[T], bool],
        cold_deadline: float,
        cold_timeout_error: Callable[[], Exception],
    ) -> tuple[T, float]:
        while True:
            with entry.lock:
                while entry.in_flight is not None and (
                    entry.state != "COMPUTING_COLD" or entry.worker_gen != entry.gen
                ):
                    rem = cold_deadline - _WALL_MONOTONIC()
                    if rem <= 0:
                        raise cold_timeout_error()
                    entry.cond.wait(timeout=rem)

                if entry.state == "FRESH" and entry.has_value:
                    return copy.deepcopy(entry.value), entry.ts  # type: ignore[return-value]

                if entry.in_flight is None:
                    entry.state = "COMPUTING_COLD"
                    entry.gen += 1
                    wait_gen = entry.gen
                    entry.worker_gen = wait_gen
                    entry.cancel_event = threading.Event()
                    entry.last_error = None
                    entry.error_gen = -1
                    entry.has_transient = False
                    entry.transient_gen = -1
                    entry.in_flight = self._submit_with_context(
                        self._run_worker,
                        entry,
                        wait_gen,
                        entry.cancel_event,
                        compute,
                        should_cache,
                        False,
                    )
                else:
                    wait_gen = entry.gen

                self._wait_cold_generation_locked(
                    entry, wait_gen, cold_deadline, cold_timeout_error
                )

                if entry.error_gen == wait_gen and entry.last_error is not None:
                    raise entry.last_error
                if entry.gen == wait_gen and entry.has_value:
                    return copy.deepcopy(entry.value), entry.ts  # type: ignore[return-value]
                if entry.transient_gen == wait_gen and entry.has_transient:
                    _ok, copied = _try_deepcopy(entry.transient_result, self.name)
                    return copied, self._clock()  # type: ignore[return-value]

    def get_or_compute_with_ts(
        self,
        key: Hashable,
        compute: Callable[[threading.Event], T],
        *,
        should_cache: Callable[[T], bool] = lambda _v: True,
        ttl_s: Optional[float] = None,
        swr_soft_deadline_s: Optional[float] = None,
        cold_timeout_s: Optional[float] = None,
        max_stale_s: Optional[float] = None,
        cold_timeout_error: Callable[[], Exception] = _default_cold_timeout_error,
    ) -> tuple[T, float]:
        effective_ttl = self._ttl_s if ttl_s is None else float(ttl_s)
        if effective_ttl <= 0:
            res = compute(threading.Event())
            return res, self._clock()
        effective_soft_deadline = (
            self._swr_soft_deadline_s if swr_soft_deadline_s is None else float(swr_soft_deadline_s)
        )
        effective_cold_timeout = (
            self._cold_timeout_s if cold_timeout_s is None else float(cold_timeout_s)
        )
        effective_max_stale = self._max_stale_s if max_stale_s is None else float(max_stale_s)
        cold_deadline = _WALL_MONOTONIC() + effective_cold_timeout

        entry = self._get_entry(key)
        now = self._clock()
        snap_ts = 0.0

        with entry.lock:
            age = (now - entry.ts) if entry.has_value else float("inf")
            if entry.state == "FRESH" and entry.has_value and age <= effective_ttl:
                val_copy = copy.deepcopy(entry.value)
                snap_ts = entry.ts
                has_hit = True
            else:
                val_copy = None
                has_hit = False

            if not has_hit and entry.has_value and age <= effective_max_stale and entry.state in ("FRESH", "STALE_REFRESHING"):
                served, stale_val, stale_ts = self._serve_stale_locked(
                    entry, compute, should_cache, effective_soft_deadline, effective_max_stale
                )
                if served:
                    return stale_val, stale_ts  # type: ignore[return-value]

            elif not has_hit and entry.has_value and age > effective_max_stale:
                entry.value = None
                entry.has_value = False
                entry.ts = 0.0
                if entry.in_flight is None:
                    entry.state = "EMPTY"
                elif entry.state == "STALE_REFRESHING" and entry.worker_gen == entry.gen:
                    entry.state = "COMPUTING_COLD"

        if has_hit:
            self._touch_lru(key)
            return val_copy, snap_ts  # type: ignore[return-value]

        return self._compute_cold(
            entry, compute, should_cache, cold_deadline, cold_timeout_error
        )

    def get_or_compute(
        self,
        key: Hashable,
        compute: Callable[[threading.Event], T],
        *,
        should_cache: Callable[[T], bool] = lambda _v: True,
        ttl_s: Optional[float] = None,
        swr_soft_deadline_s: Optional[float] = None,
        cold_timeout_s: Optional[float] = None,
        max_stale_s: Optional[float] = None,
        cold_timeout_error: Callable[[], Exception] = _default_cold_timeout_error,
    ) -> T:
        val, _ts = self.get_or_compute_with_ts(
            key,
            compute,
            should_cache=should_cache,
            ttl_s=ttl_s,
            swr_soft_deadline_s=swr_soft_deadline_s,
            cold_timeout_s=cold_timeout_s,
            max_stale_s=max_stale_s,
            cold_timeout_error=cold_timeout_error,
        )
        return val

    def invalidate(self, key: Optional[Hashable] = None) -> int:
        with self._table_lock:
            if key is None:
                entries = list(self._entries.values())
            else:
                single = self._entries.get(key)
                entries = [single] if single is not None else []

        count = 0
        for entry in entries:
            with entry.lock:
                entry.gen += 1
                entry.state = "EMPTY"
                entry.value = None
                entry.has_value = False
                entry.ts = 0.0
                entry.last_error = None
                entry.error_gen = -1
                entry.has_transient = False
                entry.transient_gen = -1
                entry.cancel_event.set()
                if entry.in_flight is not None and entry.in_flight.cancel():
                    entry.in_flight = None
                entry.cond.notify_all()
                count += 1
        return count

    def wait_idle(self, timeout_s: float = 2.0) -> bool:
        """Wait up to *timeout_s* for all currently in-flight worker futures to settle."""
        with self._table_lock:
            entries = list(self._entries.values())
        futures: list[concurrent.futures.Future] = []
        for entry in entries:
            with entry.lock:
                if entry.in_flight is not None:
                    futures.append(entry.in_flight)
        if not futures:
            return True
        _done, not_done = concurrent.futures.wait(futures, timeout=timeout_s)
        return len(not_done) == 0

    def shutdown(self, wait: bool = True, timeout_s: float = 5.0) -> None:
        with self._table_lock:
            entries = list(self._entries.values())
            self._entries.clear()
            ex = self._executor
            self._executor = None

        running_futures: list[concurrent.futures.Future] = []
        for entry in entries:
            with entry.lock:
                entry.gen += 1
                entry.state = "EMPTY"
                entry.value = None
                entry.has_value = False
                entry.ts = 0.0
                entry.cancel_event.set()
                if entry.in_flight is not None:
                    if not entry.in_flight.cancel():
                        running_futures.append(entry.in_flight)
                    entry.in_flight = None
                entry.cond.notify_all()

        if ex is not None:
            ex.shutdown(wait=False, cancel_futures=True)

        if wait and running_futures:
            concurrent.futures.wait(running_futures, timeout=timeout_s)
