"""``SlicedDelegationProtocol`` (Slice 4 / Module D3): the one place the bounded-slice delegation
contract lives, so ``delegate_tool``, ``delegate_tool_child_run``, ``turn_liveness``,
``chat_completion_stream_monitor`` and ``hermes_cli.web_server`` import constants and helpers from
here instead of each re-deriving them.

Contract (design.md §5.3):
  * ``MAX_SLICE_TIMEOUT_S = 1800`` — one delegated slice is bounded to 30 minutes; a caller asking for
    more is refused at preflight (``validate_slice_timeout``), never silently clamped.
  * ``slice{N}_manifest.json`` — a child that carries a slice id writes a durable disk checkpoint
    (``write_slice_manifest``: temp file + ``os.fsync`` + ``os.replace``) before its result returns.
  * ``subagent.heartbeat`` every ``60s`` (``SubagentHeartbeat``) so the parent/gateway sees a live child
    even while it waits on a multi-minute completion.
  * silent SSE stream (``0`` chunks) is cut over after ``180s`` (``should_cut_over_silent_stream``).
  * synchronous git/sqlite/filesystem probes are offloaded onto a bounded 4-worker pool
    (``offload_probe``) so the dashboard event loop never blocks on them (stall p99 ``< 1.0s``).

Stdlib only; no agent or FastAPI imports (importable from any of the five consumers without cycles).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import copy
import dataclasses
import json
import os
import secrets
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Hashable, Mapping, Optional, Sequence

MAX_SLICE_TIMEOUT_S = 1800
HEARTBEAT_INTERVAL_S = 60.0
HEARTBEAT_EVENT = "subagent.heartbeat"
SILENT_STREAM_CUTOVER_S = 180.0
LOCAL_PREFILL_STALE_FLOOR_S = 900.0
PROBE_POOL_MAX_WORKERS = 4
STATUS_PROBE_POOL_MAX_WORKERS = 2
PLUGIN_GATE_POOL_MAX_WORKERS = 4
CANONICAL_SLICE_IDS: tuple[str, ...] = ("slice1", "slice2", "slice3", "slice4")
RELAY_INSTANCE_NONCE: str = secrets.token_hex(16)
RELAY_HOP_ORIGIN_HEADER: str = "x-hermes-relay-hop-origin"
RELAY_SELF_HEADER: str = "x-hermes-relay-self"


# --------------------------------------------------------------------------------------------- timeout bound
def validate_slice_timeout(timeout_s: Any) -> Optional[str]:
    """``None`` when *timeout_s* is absent or within ``MAX_SLICE_TIMEOUT_S``; else the refusal message.

    Fail closed on non-numeric input: a typo must not become an unbounded delegation."""
    if timeout_s is None:
        return None
    if isinstance(timeout_s, bool):
        return f"timeout_s must be a number of seconds <= {MAX_SLICE_TIMEOUT_S}, got {timeout_s!r}."
    try:
        value = float(timeout_s)
    except (TypeError, ValueError):
        return f"timeout_s must be a number of seconds <= {MAX_SLICE_TIMEOUT_S}, got {timeout_s!r}."
    if value != value or value <= 0:  # NaN / non-positive
        return f"timeout_s must be a positive number of seconds <= {MAX_SLICE_TIMEOUT_S}, got {timeout_s!r}."
    if value > MAX_SLICE_TIMEOUT_S:
        return (
            f"timeout_s={value:g} exceeds the per-slice bound of {MAX_SLICE_TIMEOUT_S}s (30 minutes). "
            f"Split the work into independent slices (slice1..slice4) of <= {MAX_SLICE_TIMEOUT_S}s each; "
            f"monolithic multi-slice delegations are refused at preflight."
        )
    return None


# --------------------------------------------------------------------------------------------- manifest
@dataclasses.dataclass(frozen=True)
class SliceManifest:
    """Durable per-slice checkpoint. ``timestamp_utc`` defaults to now (UTC, ``Z``-suffixed)."""

    slice_id: str
    repo_root: str
    head_sha: str
    modified_files_sha256: Mapping[str, str]
    proof_commands: Sequence[str]
    proof_exit_code: int
    timestamp_utc: str = ""

    def __post_init__(self) -> None:
        if self.slice_id not in CANONICAL_SLICE_IDS:
            raise ValueError(f"slice_id must be one of {CANONICAL_SLICE_IDS}, got {self.slice_id!r}")
        if not self.timestamp_utc:
            object.__setattr__(self, "timestamp_utc", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    @property
    def filename(self) -> str:
        return f"{self.slice_id}_manifest.json"

    def to_json(self) -> dict[str, Any]:
        return {
            "slice_id": self.slice_id, "repo_root": self.repo_root, "head_sha": self.head_sha,
            "modified_files_sha256": dict(self.modified_files_sha256), "proof_commands": list(self.proof_commands),
            "proof_exit_code": int(self.proof_exit_code), "timestamp_utc": self.timestamp_utc,
        }


def write_slice_manifest(directory: Path, manifest: SliceManifest) -> Path:
    """Write ``<directory>/<slice_id>_manifest.json`` durably: temp file, ``os.fsync``, ``os.replace``.

    Returns the final path. The fsync happens BEFORE the rename so a crash can never leave a
    half-written manifest at the canonical name."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / manifest.filename
    tmp = directory / f".{manifest.filename}.tmp.{os.getpid()}.{threading.get_ident()}"
    payload = json.dumps(manifest.to_json(), indent=2, sort_keys=True) + "\n"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)
    return target


# --------------------------------------------------------------------------------------------- heartbeat
class SubagentHeartbeat:
    """Emit ``subagent.heartbeat`` once per ``interval_s`` of elapsed wall time.

    ``tick(now)`` is pure bookkeeping (callers drive it from whatever scheduler they already run) and
    returns ``True`` exactly when an event was emitted. ``emit`` has the ``_safe_progress`` shape:
    ``emit(kind, **fields)``."""

    def __init__(self, emit: Callable[..., Any], *, subagent_id: Optional[str], interval_s: float = HEARTBEAT_INTERVAL_S,
                 started_at: Optional[float] = None):
        self._emit = emit
        self.subagent_id = subagent_id
        self.interval_s = float(interval_s)
        # Anchored on the first ``tick()`` when not given, so callers that drive a synthetic clock and callers
        # that pass ``time.monotonic()`` both measure elapsed time from the same origin.
        self.started_at: Optional[float] = None if started_at is None else float(started_at)
        self._last_emit: Optional[float] = None
        self.emitted = 0

    def tick(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else float(now)
        if self.started_at is None:
            self.started_at = now
        anchor = self.started_at if self._last_emit is None else self._last_emit
        if now - anchor < self.interval_s:
            return False
        self._last_emit = now
        self.emitted += 1
        try:
            self._emit(HEARTBEAT_EVENT, subagent_id=self.subagent_id, elapsed_s=round(now - self.started_at, 3),
                       interval_s=self.interval_s, beat=self.emitted)
        except Exception:
            pass  # a progress sink failure must never end a healthy child
        return True


def subagent_heartbeat(emit: Callable[..., Any], *, subagent_id: Optional[str],
                       interval_s: float = HEARTBEAT_INTERVAL_S) -> SubagentHeartbeat:
    """Build the 60s ``subagent.heartbeat`` emitter for one delegated child (``emit(kind, **fields)``)."""
    return SubagentHeartbeat(emit, subagent_id=subagent_id, interval_s=interval_s)


# --------------------------------------------------------------------------------------------- silent stream
def resolve_silent_stream_cutover_s(
    *,
    waits_like_local: bool = False,
    stream_stale_timeout: Optional[float] = None,
    explicit_cutover_s: Optional[float] = None,
) -> float:
    """Effective 0-chunk silent-stream cutover ceiling in seconds.

    Cloud streams default to ``SILENT_STREAM_CUTOVER_S`` (180 s). Local/LAN endpoints with long
    prefill budgets (``stream_stale_timeout >= 900``) scale the silent cutover up to
    ``stream_stale_timeout`` so large-context LAN prefills are not killed every 3 minutes unless an
    explicit cutover override (``explicit_cutover_s`` or ``HERMES_SILENT_STREAM_CUTOVER_S``) is set.
    """
    if (
        explicit_cutover_s is not None
        and not isinstance(explicit_cutover_s, bool)
        and float(explicit_cutover_s) > 0
    ):
        return float(explicit_cutover_s)
    raw_env = os.environ.get("HERMES_SILENT_STREAM_CUTOVER_S", "").strip()
    if raw_env:
        try:
            parsed = float(raw_env)
            if parsed == parsed and parsed > 0:
                return parsed
        except ValueError:
            pass
    if (
        waits_like_local
        and stream_stale_timeout is not None
        and not isinstance(stream_stale_timeout, bool)
        and float(stream_stale_timeout) >= LOCAL_PREFILL_STALE_FLOOR_S
    ):
        return float(stream_stale_timeout)
    return SILENT_STREAM_CUTOVER_S


def should_cut_over_silent_stream(*, last_chunk_at: float, now: float, chunks_delivered: int,
                                  cutover_s: float = SILENT_STREAM_CUTOVER_S) -> bool:
    """``True`` when an upstream SSE stream delivered ``0`` chunks for ``cutover_s`` seconds.

    Streams that already delivered chunks are governed by the provider stale timer (their patience may
    legitimately be longer for reasoning models); the silent-cutover rule is strictly for the start-to-first-chunk
    gap."""
    if chunks_delivered > 0:
        return False
    return (now - last_chunk_at) > cutover_s


# --------------------------------------------------------------------------------------------- api slow trace
_API_SLOW_TRACE: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "hermes_api_slow_trace", default=None,
)
_API_SLOW_TRACE_LOCK = threading.Lock()
_EXTERNAL_GIT_RPC_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/git/review/pr-list"),
        ("GET", "/api/git/github-pr"),
    }
)


def bind_api_slow_trace(trace: dict[str, Any]) -> contextvars.Token[Optional[dict[str, Any]]]:
    """Bind *trace* for the active request so executor hops and caches attribute latency cleanly."""
    trace.setdefault("queue_wait_ms", 0.0)
    trace.setdefault("pool", "none")
    trace.setdefault("cache_status", "none")
    trace.setdefault("self_relay", False)
    return _API_SLOW_TRACE.set(trace)


def reset_api_slow_trace(token: contextvars.Token[Optional[dict[str, Any]]]) -> None:
    """Restore previous slow-route trace token."""
    _API_SLOW_TRACE.reset(token)


def record_pool_queue_wait(pool_name: str, wait_ms: float) -> None:
    """Accumulate executor submit-to-start wait (ms) and record the dominant pool name."""
    trace = _API_SLOW_TRACE.get()
    if not isinstance(trace, dict):
        return
    w = max(0.0, float(wait_ms))
    with _API_SLOW_TRACE_LOCK:
        trace["queue_wait_ms"] = float(trace.get("queue_wait_ms") or 0.0) + w
        prev_max = float(trace.get("_max_pool_wait_ms") or -1.0)
        if trace.get("pool") in (None, "", "none") or w >= prev_max:
            trace["pool"] = str(pool_name or "none")
            trace["_max_pool_wait_ms"] = w


def record_route_cache_status(status: str) -> None:
    """Stamp ``hit`` / ``miss`` / ``stale-revalidating`` into the active slow-route trace."""
    trace = _API_SLOW_TRACE.get()
    if isinstance(trace, dict) and status:
        with _API_SLOW_TRACE_LOCK:
            trace["cache_status"] = str(status)


def mark_api_self_relay() -> None:
    """Mark the outer `/api/relay/<self>/*` trace so duplicate `[API_ROUTE_SLOW]` is suppressed."""
    trace = _API_SLOW_TRACE.get()
    if isinstance(trace, dict):
        with _API_SLOW_TRACE_LOCK:
            trace["self_relay"] = True


def classify_api_slow_route_class(
    method: str,
    path: str,
    *,
    local_threshold_ms: float = 2000.0,
    relay_threshold_ms: float = 5000.0,
    external_git_threshold_ms: float = 5000.0,
) -> tuple[str, float]:
    """Return ``(route_class, effective_threshold_ms)`` for a non-plugin `/api/*` request."""
    if path.startswith("/api/relay/") or path == "/api/relay":
        return "relay_proxy", float(relay_threshold_ms)
    if (method.upper(), path) in _EXTERNAL_GIT_RPC_ROUTES:
        return "external_git_rpc", float(external_git_threshold_ms)
    return "local_api", float(local_threshold_ms)


def classify_api_slow_outcome(
    *,
    route_class: str,
    status_code: int,
    elapsed_ms: float,
    threshold_ms: float,
    loop_lag_ms: float,
    queue_wait_ms: float,
    cache_status: str,
) -> str:
    """Classify a slow `/api/*` request following the strict Wave 2 priority ladder."""
    if loop_lag_ms >= 500.0 or (loop_lag_ms >= 250.0 and loop_lag_ms >= 0.25 * elapsed_ms):
        return "loop_stall"
    starvation_floor = max(250.0, 0.5 * min(elapsed_ms, max(threshold_ms, 1.0)))
    if queue_wait_ms >= starvation_floor:
        return "pool_queue_starvation"
    if route_class == "relay_proxy":
        return "relay_upstream_409" if status_code == 409 else "relay_upstream_slow"
    if status_code == 504:
        return "handler_timeout"
    if status_code >= 500:
        return "upstream_failure"
    if status_code == 304 or cache_status in ("hit", "304", "stale-revalidating", "not-modified"):
        return "slow_cache_hit"
    return "slow_ok"


# --------------------------------------------------------------------------------------------- probe offload
_POOL_LOCK = threading.Lock()
_POOL: Optional[concurrent.futures.ThreadPoolExecutor] = None
_STATUS_POOL: Optional[concurrent.futures.ThreadPoolExecutor] = None
_PLUGIN_GATE_POOL: Optional[concurrent.futures.ThreadPoolExecutor] = None
_CACHE_SENTINEL = object()


def probe_pool() -> concurrent.futures.ThreadPoolExecutor:
    """Process-wide bounded pool (``max_workers=4``) for synchronous git/sqlite/filesystem probes."""
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=PROBE_POOL_MAX_WORKERS, thread_name_prefix="hermes-probe")
        return _POOL


def status_probe_pool() -> concurrent.futures.ThreadPoolExecutor:
    """Dedicated bounded pool (``max_workers=2``) isolating ``/api/status`` SQLite probes from git ops."""
    global _STATUS_POOL
    with _POOL_LOCK:
        if _STATUS_POOL is None:
            _STATUS_POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=STATUS_PROBE_POOL_MAX_WORKERS, thread_name_prefix="hermes-status-probe")
        return _STATUS_POOL


def plugin_gate_pool() -> concurrent.futures.ThreadPoolExecutor:
    """Dedicated bounded pool (``max_workers=4``) isolating plugin consent gates and hosted target lookups."""
    global _PLUGIN_GATE_POOL
    with _POOL_LOCK:
        if _PLUGIN_GATE_POOL is None:
            _PLUGIN_GATE_POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=PLUGIN_GATE_POOL_MAX_WORKERS, thread_name_prefix="hermes-plugin-gate")
        return _PLUGIN_GATE_POOL


async def _offload_on_pool(
    pool: concurrent.futures.ThreadPoolExecutor,
    pool_name: str,
    fn: Callable[..., Any],
    /,
    *args: Any,
    **kwargs: Any,
) -> Any:
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    t_submit = time.perf_counter()

    def _run() -> Any:
        record_pool_queue_wait(pool_name, (time.perf_counter() - t_submit) * 1000.0)
        return fn(*args, **kwargs)

    return await loop.run_in_executor(pool, ctx.run, _run)


async def offload_probe(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run a blocking probe on ``probe_pool()`` and await it without stalling the event loop.

    ``asyncio.to_thread`` semantics (contextvars propagate) on the bounded pool rather than the loop's default
    executor, so a burst of slow probes can never exhaust the executor the rest of the app relies on."""
    return await _offload_on_pool(probe_pool(), "probe-pool", fn, *args, **kwargs)


async def offload_status_probe(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run a blocking SQLite status probe on ``status_probe_pool()`` recording ``pool=status-probe``."""
    return await _offload_on_pool(status_probe_pool(), "status-probe", fn, *args, **kwargs)


async def offload_plugin_gate(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run plugin consent/target-resolution work on ``plugin_gate_pool()`` recording ``pool=plugin-gate``."""
    return await _offload_on_pool(plugin_gate_pool(), "plugin-gate", fn, *args, **kwargs)


class BoundedLRUTTLCache:
    """Thread-safe bounded LRU TTL cache with per-loop asyncio singleflight coalescing."""

    def __init__(self, *, max_entries: int = 256, clock: Callable[[], float] = time.monotonic) -> None:
        self._max_entries = max(1, int(max_entries))
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self._inflight: dict[tuple[asyncio.AbstractEventLoop, Hashable], asyncio.Task[Any]] = {}

    @property
    def sentinel(self) -> object:
        return _CACHE_SENTINEL

    def get(self, key: Hashable) -> Any:
        now = self._clock()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return _CACHE_SENTINEL
            expires_at, val = item
            if now >= expires_at:
                self._entries.pop(key, None)
                return _CACHE_SENTINEL
            self._entries.move_to_end(key)
            return val

    def put(self, key: Hashable, value: Any, *, ttl_s: float) -> None:
        if ttl_s <= 0.0:
            return
        now = self._clock()
        with self._lock:
            self._entries.pop(key, None)
            while len(self._entries) >= self._max_entries:
                self._entries.popitem(last=False)
            self._entries[key] = (now + float(ttl_s), value)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    async def run_singleflight(self, key: Hashable, coro_factory: Callable[[], Any]) -> Any:
        loop = asyncio.get_running_loop()
        slot = (loop, key)
        task = self._inflight.get(slot)
        if task is None or task.done():
            task = asyncio.create_task(coro_factory())
            self._inflight[slot] = task

            def _cleanup(done: asyncio.Task[Any], bound_slot: tuple[asyncio.AbstractEventLoop, Hashable] = slot) -> None:
                if self._inflight.get(bound_slot) is done:
                    self._inflight.pop(bound_slot, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)


def swr_try_get_fresh(cache: Any, key: Hashable, *, ttl_s: Optional[float] = None) -> tuple[bool, Any]:
    """Non-blocking warm peek into a ``SingleflightSWRCache`` entry within its fresh TTL."""
    effective_ttl = cache._ttl_s if ttl_s is None else float(ttl_s)
    if effective_ttl <= 0.0:
        return False, None
    with cache._table_lock:
        entry = cache._entries.get(key)
        if entry is None:
            return False, None
        cache._entries.move_to_end(key)
    now = cache._clock()
    with entry.lock:
        if entry.state == "FRESH" and entry.has_value and (now - entry.ts) <= effective_ttl:
            return True, copy.deepcopy(entry.value)
    return False, None
