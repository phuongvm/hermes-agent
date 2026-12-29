"""Regression tests for bounded Happy-Eyeballs DNS resolution, TTL caching, event-loop sync-DNS warnings,
and the AST gate forbidding direct sync httpx calls inside async def handlers (Task 8.2).
"""

from __future__ import annotations

from collections import OrderedDict
import ast
import asyncio
import logging
import socket
import threading
import time
from pathlib import Path

import pytest

import hermes_bootstrap as hb
from tests.waiting import wait_until


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_happy_eyeballs_dns_timeout_bounded_to_3s_and_ttl_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario: Hung socket.getaddrinfo times out in <= 3.5s (not 10s), and positive (30s) / negative (3s) TTL cache works cleanly."""
    assert hasattr(hb, "_resolve_addrinfos_bounded"), "_resolve_addrinfos_bounded missing"
    assert hasattr(hb, "invalidate_dns_cache"), "invalidate_dns_cache missing"
    hb.invalidate_dns_cache()

    hang_gate = threading.Event()

    def _hung_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        hang_gate.wait(timeout=10.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]

    monkeypatch.setattr(socket, "getaddrinfo", _hung_getaddrinfo)
    # Clamp timeout override slightly or test real 3.0s deadline directly: spec requires <= 3.5s when timeout=15.0!
    t0 = time.perf_counter()
    try:
        with pytest.raises(TimeoutError):
            hb._happy_eyeballs_create_connection(("slow.example", 443), timeout=15.0)
        elapsed = time.perf_counter() - t0
        assert elapsed <= 3.5, f"DNS resolution took {elapsed:.2f}s (> 3.5s cap)"
    finally:
        hang_gate.set()

    # Verify positive (30s) and negative (3s) TTL cache when production/test cache flag is enabled.
    hb.invalidate_dns_cache()
    now = [5_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    calls = {"n": 0, "fail": True}

    def _counting_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        calls["n"] += 1
        if calls["fail"]:
            raise socket.gaierror(socket.EAI_AGAIN, "temporary failure in name resolution")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]

    monkeypatch.setattr(socket, "getaddrinfo", _counting_getaddrinfo)

    # Negative cache holds for 3.0s.
    with pytest.raises(socket.gaierror):
        hb._resolve_addrinfos_bounded("flaky.example", 443, timeout=5.0)
    assert calls["n"] == 1
    now[0] += 1.5
    with pytest.raises(socket.gaierror):
        hb._resolve_addrinfos_bounded("flaky.example", 443, timeout=5.0)
    assert calls["n"] == 1

    # Past 3.0s negative TTL -> re-queries and caches positive result for 30.0s.
    now[0] += 2.0
    calls["fail"] = False
    res1 = hb._resolve_addrinfos_bounded("flaky.example", 443, timeout=5.0)
    assert len(res1) == 1
    assert calls["n"] == 2

    now[0] += 20.0  # within 30.0s positive TTL
    res2 = hb._resolve_addrinfos_bounded("flaky.example", 443, timeout=5.0)
    assert res2 == res1
    assert calls["n"] == 2

    now[0] += 15.0  # age = 35.0s > 30.0s positive TTL -> re-queries
    res3 = hb._resolve_addrinfos_bounded("flaky.example", 443, timeout=5.0)
    assert res3 == res1
    assert calls["n"] == 3
    hb.invalidate_dns_cache()


def test_sync_dns_on_running_event_loop_emits_rate_limited_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Scenario: Non-cached sync DNS resolution on a running asyncio event-loop thread emits rate-limited [EVENT_LOOP_SYNC_DNS] warning with host and caller frame."""
    hb.invalidate_dns_cache()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, family=0, type=0, proto=0, flags=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))
        ],
    )

    async def _on_event_loop() -> None:
        hb._resolve_addrinfos_bounded("loop-sync.example", 443, timeout=2.0)
        hb._resolve_addrinfos_bounded("loop-sync.example", 443, timeout=2.0)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hermes_bootstrap"):
        asyncio.run(_on_event_loop())

    warns = [r.getMessage() for r in caplog.records if "[EVENT_LOOP_SYNC_DNS]" in r.getMessage()]
    assert len(warns) == 1, f"Expected 1 rate-limited [EVENT_LOOP_SYNC_DNS] warning, got {warns}"
    assert "loop-sync.example" in warns[0]
    assert "test_hermes_bootstrap_resolve_timeout.py" in warns[0]
    hb.invalidate_dns_cache()


def test_async_handlers_in_gateway_cli_and_tui_gateway_do_not_call_sync_httpx() -> None:
    """Scenario: Zero async def functions in gateway/, hermes_cli/, or tui_gateway/ directly invoke synchronous httpx methods."""
    sync_methods = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream", "Client"}
    violations: list[str] = []

    for sub in ("gateway", "hermes_cli", "tui_gateway"):
        root = REPO_ROOT / sub
        for py in sorted(root.rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8", errors="replace"), filename=str(py))

            def _scan_body(stmts: list[ast.stmt], async_fn_name: str) -> None:
                for stmt in stmts:
                    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        continue
                    for node in ast.walk(stmt):
                        if node is not stmt and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                            continue
                        if (
                            isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Attribute)
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id == "httpx"
                            and node.func.attr in sync_methods
                        ):
                            rel = py.relative_to(REPO_ROOT).as_posix()
                            violations.append(f"{rel}:{node.lineno} in async def {async_fn_name}: httpx.{node.func.attr}(...)")

            for item in ast.walk(tree):
                if isinstance(item, ast.AsyncFunctionDef):
                    _scan_body(item.body, item.name)

    assert violations == [], f"Synchronous httpx calls inside async def functions: {violations}"


def _dns_pool_is_idle() -> bool:
    pool = hb._DNS_RESOLVER_POOL
    with pool._lock:
        return pool._idle >= pool._workers


def _wait_for_dns_pool_idle(timeout_s: float = 5.0) -> None:
    wait_until(_dns_pool_is_idle, timeout=timeout_s, what="DNS resolver pool idle")


def test_stale_on_timeout_fallback_within_1800s_rate_limited_and_no_negative_write(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Task 2.1(a): Expired positive cache falls back to <=1800s _DNS_LAST_GOOD on timeout with rate-limited [DNS_STALE_FALLBACK] and no negative cache write."""
    hb.invalidate_dns_cache()
    now = [1_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, family=0, type=0, proto=0, flags=0: list(good_addr))

    assert hb._resolve_addrinfos_bounded("relay.example", 443, timeout=2.0) == good_addr

    # Advance 60s: past 30s positive TTL, within 1800s stale window.
    now[0] += 60.0
    hang_gate = threading.Event()

    def _hung_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        hang_gate.wait(timeout=2.0)
        return list(good_addr)

    monkeypatch.setattr(socket, "getaddrinfo", _hung_getaddrinfo)
    caplog.clear()
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_bootstrap"):
            res1 = hb._resolve_addrinfos_bounded("relay.example", 443, timeout=0.05)
            now[0] += 10.0  # Still within 60s rate-limit window
            res2 = hb._resolve_addrinfos_bounded("relay.example", 443, timeout=0.05)
            assert res1 == good_addr
            assert res2 == good_addr

            warns = [r.getMessage() for r in caplog.records if "[DNS_STALE_FALLBACK]" in r.getMessage()]
            assert len(warns) == 1, f"Expected 1 rate-limited [DNS_STALE_FALLBACK] warning, got {warns}"
            assert "host=relay.example" in warns[0]
            assert "port=443" in warns[0]
            assert "stale_age_s=60.0" in warns[0]

            # Verify no negative TimeoutError entry was written into _DNS_CACHE.
            with hb._DNS_CACHE_LOCK:
                assert (("relay.example", 443), 0, socket.SOCK_STREAM) not in hb._DNS_CACHE

            # Advance past 60s warning interval -> emits a second warning.
            now[0] += 60.0
            res3 = hb._resolve_addrinfos_bounded("relay.example", 443, timeout=0.05)
            assert res3 == good_addr
            warns_after = [r.getMessage() for r in caplog.records if "[DNS_STALE_FALLBACK]" in r.getMessage()]
            assert len(warns_after) == 2
    finally:
        hang_gate.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_stale_on_timeout_expires_past_1800s_and_tags_dns_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2.1(b): Stale entry older than 1800.0s is evicted on timeout and raises tagged TimeoutError."""
    hb.invalidate_dns_cache()
    now = [1_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, family=0, type=0, proto=0, flags=0: list(good_addr))
    assert hb._resolve_addrinfos_bounded("Relay.Example.", 443, timeout=2.0) == good_addr

    now[0] += 1800.1
    started = threading.Event()
    hang_gate = threading.Event()
    calls = {"n": 0}

    def _hung_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        calls["n"] += 1
        started.set()
        hang_gate.wait(timeout=3.0)
        return list(good_addr)

    monkeypatch.setattr(socket, "getaddrinfo", _hung_getaddrinfo)
    try:
        with pytest.raises(TimeoutError) as exc_first:
            hb._resolve_addrinfos_bounded("Relay.Example.", 443, timeout=0.05)
        assert started.wait(timeout=3.0)
        assert getattr(exc_first.value, "_hermes_dns_timeout", False) is True
        assert getattr(exc_first.value, "_hermes_dns_host", None) == "relay.example"
        assert calls["n"] == 1

        # Cached 3s negative TimeoutError also preserves _hermes_dns_timeout and _hermes_dns_host.
        now[0] += 1.0
        with pytest.raises(TimeoutError) as exc_cached:
            hb._resolve_addrinfos_bounded("Relay.Example.", 443, timeout=0.05)
        assert getattr(exc_cached.value, "_hermes_dns_timeout", False) is True
        assert getattr(exc_cached.value, "_hermes_dns_host", None) == "relay.example"
        assert calls["n"] == 1
    finally:
        hang_gate.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_gaierror_never_falls_back_to_stale_last_good(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Task 2.1(c): socket.gaierror propagates immediately even when <=1800s _DNS_LAST_GOOD exists."""
    hb.invalidate_dns_cache()
    now = [1_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, family=0, type=0, proto=0, flags=0: list(good_addr))
    assert hb._resolve_addrinfos_bounded("relay.example", 443, timeout=2.0) == good_addr
    with hb._DNS_CACHE_LOCK:
        assert (("relay.example", 443), 0, socket.SOCK_STREAM) in hb._DNS_LAST_GOOD

    now[0] += 60.0

    def _failing_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _failing_getaddrinfo)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hermes_bootstrap"):
        with pytest.raises(socket.gaierror):
            hb._resolve_addrinfos_bounded("relay.example", 443, timeout=2.0)

    assert not [r for r in caplog.records if "[DNS_STALE_FALLBACK]" in r.getMessage()]
    hb.invalidate_dns_cache()


def test_singleflight_coalesces_concurrent_same_key_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 2.1(d): Concurrent callers for the same (host, port, family, socktype) share one socket.getaddrinfo execution."""
    hb.invalidate_dns_cache()
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)

    started = threading.Event()
    release = threading.Event()
    # 4 caller threads + main test thread synchronize after flight acquisition and before getaddrinfo completes.
    coalesced_barrier = threading.Barrier(5)
    count_lock = threading.Lock()
    calls = {"n": 0}
    expected = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]

    orig_warn = hb._maybe_warn_event_loop_sync_dns

    def _sync_after_flight_acquire(host, port) -> None:
        orig_warn(host, port)
        coalesced_barrier.wait(timeout=5.0)

    monkeypatch.setattr(hb, "_maybe_warn_event_loop_sync_dns", _sync_after_flight_acquire)

    def _slow_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        with count_lock:
            calls["n"] += 1
        started.set()
        release.wait(timeout=5.0)
        return list(expected)

    monkeypatch.setattr(socket, "getaddrinfo", _slow_getaddrinfo)

    results: list[list[tuple]] = []
    errors: list[BaseException] = []
    res_lock = threading.Lock()

    def _caller() -> None:
        try:
            out = hb._resolve_addrinfos_bounded("coalesce.example", 443, timeout=5.0)
            with res_lock:
                results.append(out)
        except BaseException as exc:
            with res_lock:
                errors.append(exc)

    t1 = threading.Thread(target=_caller)
    t1.start()
    assert started.wait(timeout=3.0), "First lookup did not start"

    peers = [threading.Thread(target=_caller) for _ in range(3)]
    for t in peers:
        t.start()

    try:
        # Deterministically confirm all 4 callers acquired the active flight while getaddrinfo is still blocked.
        coalesced_barrier.wait(timeout=5.0)
        assert calls["n"] == 1
    finally:
        release.set()

    t1.join(timeout=3.0)
    for t in peers:
        t.join(timeout=3.0)

    assert errors == []
    assert len(results) == 4
    assert all(r == expected for r in results)
    assert calls["n"] == 1
    with hb._DNS_CACHE_LOCK:
        assert hb._DNS_IN_FLIGHT == {}
    hb.invalidate_dns_cache()


def test_late_completion_warms_cache_overwriting_negative_timeout_and_updating_last_good(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2.1(e): Timed-out cold lookup completing late overwrites negative TimeoutError in _DNS_CACHE and populates _DNS_LAST_GOOD."""
    hb.invalidate_dns_cache()
    now = [2_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    expected = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.1.79", 443))]

    def _delayed_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        calls["n"] += 1
        started.set()
        release.wait(timeout=2.0)
        return list(expected)

    monkeypatch.setattr(socket, "getaddrinfo", _delayed_getaddrinfo)
    try:
        with pytest.raises(TimeoutError):
            hb._resolve_addrinfos_bounded("late.example", 443, timeout=0.05)
        assert started.wait(timeout=3.0)
        assert calls["n"] == 1

        # Let the worker finish late at t + 0.5s (inside the 3.0s negative TTL window).
        now[0] += 0.5
        release.set()
        _wait_for_dns_pool_idle()

        # Subsequent call within original 3.0s negative window gets the late-warmed positive result without a 2nd OS call.
        assert hb._resolve_addrinfos_bounded("late.example", 443, timeout=1.0) == expected
        assert calls["n"] == 1

        # Past 30.0s positive TTL, a fresh timeout now succeeds via late-warmed _DNS_LAST_GOOD.
        now[0] += 45.0
        hang_again = threading.Event()
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, port, family=0, type=0, proto=0, flags=0: (hang_again.wait(timeout=2.0), list(expected))[1],
        )
        try:
            assert hb._resolve_addrinfos_bounded("late.example", 443, timeout=0.05) == expected
        finally:
            hang_again.set()
            _wait_for_dns_pool_idle()
    finally:
        release.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_invalidate_dns_cache_generation_fences_in_flight_late_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2.1(f): Pre-invalidation in-flight worker discards late result when invalidate_dns_cache() bumped _DNS_CACHE_GEN."""
    hb.invalidate_dns_cache()
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)

    started = threading.Event()
    release = threading.Event()
    expected = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]

    def _delayed_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        started.set()
        release.wait(timeout=2.0)
        return list(expected)

    monkeypatch.setattr(socket, "getaddrinfo", _delayed_getaddrinfo)
    try:
        with pytest.raises(TimeoutError):
            hb._resolve_addrinfos_bounded("fenced.example", 443, timeout=0.05)
        assert started.wait(timeout=3.0)

        # Invalidate while worker is still running -> increments _DNS_CACHE_GEN.
        hb.invalidate_dns_cache()
        gen_after_invalidate = hb._DNS_CACHE_GEN

        release.set()
        _wait_for_dns_pool_idle()

        with hb._DNS_CACHE_LOCK:
            assert hb._DNS_CACHE_GEN == gen_after_invalidate
            assert len(hb._DNS_CACHE) == 0
            assert len(hb._DNS_LAST_GOOD) == 0
            assert len(hb._DNS_IN_FLIGHT) == 0
    finally:
        release.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_clear_dns_timeout_negative_cache_is_host_and_timeout_surgical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2.1(g): clear_dns_timeout_negative_cache(host) removes only normalized host's negative TimeoutError entries."""
    hb.invalidate_dns_cache()
    now = [3_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    hang_gate = threading.Event()
    good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]

    def _router_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if int(port) in (443, 8443) and str(host).strip().lower().rstrip(".") in ("relay.example", "other-timeout.example"):
            hang_gate.wait(timeout=2.0)
            return list(good_addr)
        if int(port) == 80:
            raise socket.gaierror(socket.EAI_NONAME, "nxdomain")
        return list(good_addr)

    monkeypatch.setattr(socket, "getaddrinfo", _router_getaddrinfo)
    try:
        # 1. Two negative TimeoutError entries for relay.example (mixed case / trailing dot, different ports).
        with pytest.raises(TimeoutError):
            hb._resolve_addrinfos_bounded("Relay.Example", 443, timeout=0.05)
        with pytest.raises(TimeoutError):
            hb._resolve_addrinfos_bounded("relay.example.", 8443, timeout=0.05)
        # 2. Negative TimeoutError entry for another host.
        with pytest.raises(TimeoutError):
            hb._resolve_addrinfos_bounded("other-timeout.example", 443, timeout=0.05)
        # 3. Negative socket.gaierror entry on relay.example:80.
        with pytest.raises(socket.gaierror):
            hb._resolve_addrinfos_bounded("relay.example", 80, timeout=1.0)
        # 4. Positive entry + _DNS_LAST_GOOD on relay.example:9443.
        assert hb._resolve_addrinfos_bounded("relay.example", 9443, timeout=1.0) == good_addr

        gen_before = hb._DNS_CACHE_GEN
        assert hb.clear_dns_timeout_negative_cache(None) == 0
        assert hb.clear_dns_timeout_negative_cache("") == 0
        assert hb.clear_dns_timeout_negative_cache("  . ") == 0

        removed = hb.clear_dns_timeout_negative_cache("  RELAY.EXAMPLE. ")
        assert removed == 2

        with hb._DNS_CACHE_LOCK:
            assert hb._DNS_CACHE_GEN == gen_before
            assert (("Relay.Example", 443), 0, socket.SOCK_STREAM) not in hb._DNS_CACHE
            assert (("relay.example.", 8443), 0, socket.SOCK_STREAM) not in hb._DNS_CACHE
            # Other host TimeoutError preserved:
            assert (("other-timeout.example", 443), 0, socket.SOCK_STREAM) in hb._DNS_CACHE
            # Same host gaierror preserved:
            assert (("relay.example", 80), 0, socket.SOCK_STREAM) in hb._DNS_CACHE
            # Same host positive + _DNS_LAST_GOOD preserved:
            assert (("relay.example", 9443), 0, socket.SOCK_STREAM) in hb._DNS_CACHE
            assert (("relay.example", 9443), 0, socket.SOCK_STREAM) in hb._DNS_LAST_GOOD
    finally:
        hang_gate.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_permanently_stuck_dns_flight_retires_on_timeout_allowing_retry_recovery_and_fences_old_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v2 Finding 3: Timed-out flight retires from _DNS_IN_FLIGHT so retry launches a fresh lookup, and the old flight cannot clobber newer cache/_DNS_LAST_GOOD."""
    hb.invalidate_dns_cache()
    now = [4_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    stuck_started = threading.Event()
    stuck_release = threading.Event()
    count_lock = threading.Lock()
    calls = {"n": 0}
    stale_old_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.51.100.9", 443))]
    fresh_good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]

    def _first_stuck_then_fast_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        with count_lock:
            calls["n"] += 1
            call_no = calls["n"]
        if call_no == 1:
            stuck_started.set()
            stuck_release.wait(timeout=5.0)
            return list(stale_old_addr)
        return list(fresh_good_addr)

    monkeypatch.setattr(socket, "getaddrinfo", _first_stuck_then_fast_getaddrinfo)
    try:
        with pytest.raises(TimeoutError):
            hb._resolve_addrinfos_bounded("stuck.example", 443, timeout=0.05)
        assert stuck_started.wait(timeout=3.0)
        assert calls["n"] == 1

        # Simulate urllib_security retry after 0.25s clearing host negative timeout cache while call 1 stays hung.
        now[0] += 0.25
        assert hb.clear_dns_timeout_negative_cache("stuck.example") == 1

        recovered = hb._resolve_addrinfos_bounded("stuck.example", 443, timeout=2.0)
        assert recovered == fresh_good_addr
        assert calls["n"] == 2

        # Release the retired call-1 worker late and prove it does not overwrite call-2's newer positive cache or _DNS_LAST_GOOD.
        now[0] += 1.0
        stuck_release.set()
        _wait_for_dns_pool_idle()

        assert hb._resolve_addrinfos_bounded("stuck.example", 443, timeout=2.0) == fresh_good_addr
        with hb._DNS_CACHE_LOCK:
            assert hb._DNS_LAST_GOOD[(("stuck.example", 443), 0, socket.SOCK_STREAM)][1] == tuple(fresh_good_addr)
    finally:
        stuck_release.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_cache_and_inflight_checked_under_single_lock_without_redundant_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v2 Finding 4: Initial _DNS_CACHE check and _DNS_IN_FLIGHT join/registration occur atomically under one _DNS_CACHE_LOCK acquisition."""
    hb.invalidate_dns_cache()
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)

    t1_in_resolver = threading.Event()
    release_t1 = threading.Event()
    t1_finished = threading.Event()
    count_lock = threading.Lock()
    calls = {"n": 0}
    expected = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]

    def _controlled_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        with count_lock:
            calls["n"] += 1
        t1_in_resolver.set()
        release_t1.wait(timeout=5.0)
        return list(expected)

    monkeypatch.setattr(socket, "getaddrinfo", _controlled_getaddrinfo)

    t1_result: list[list[tuple]] = []

    def _run_t1() -> None:
        try:
            t1_result.append(hb._resolve_addrinfos_bounded("boundary.example", 443, timeout=5.0))
        finally:
            t1_finished.set()

    main_thread = threading.current_thread()
    orig_warn = hb._maybe_warn_event_loop_sync_dns

    def _complete_t1_during_t2_warn(host, port) -> None:
        orig_warn(host, port)
        if threading.current_thread() is main_thread:
            release_t1.set()
            assert t1_finished.wait(timeout=3.0)

    # Install before starting T1 and restrict synchronization to main_thread (T2) so T1 can never self-wait.
    monkeypatch.setattr(hb, "_maybe_warn_event_loop_sync_dns", _complete_t1_during_t2_warn)
    t1 = threading.Thread(target=_run_t1)
    t1.start()
    assert t1_in_resolver.wait(timeout=3.0)
    try:
        t2_out = hb._resolve_addrinfos_bounded("boundary.example", 443, timeout=5.0)
        t1.join(timeout=3.0)
        assert t1_result == [expected]
        assert t2_out == expected
        assert calls["n"] == 1
    finally:
        release_t1.set()
        t1.join(timeout=3.0)
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_definitive_gaierror_evicts_last_good_preventing_stale_resurrection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v2 Finding 5: t=0 positive -> t=31 socket.gaierror evicts _DNS_LAST_GOOD -> t=35 timeout raises TimeoutError instead of resurrecting deleted address."""
    hb.invalidate_dns_cache()
    now = [5_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, family=0, type=0, proto=0, flags=0: list(good_addr))
    assert hb._resolve_addrinfos_bounded("retire-gai.example", 443, timeout=2.0) == good_addr

    # t=31: fresh positive TTL expired; authoritative NXDOMAIN arrives.
    now[0] += 31.0
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, family=0, type=0, proto=0, flags=0: (_ for _ in ()).throw(
            socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        ),
    )
    with pytest.raises(socket.gaierror):
        hb._resolve_addrinfos_bounded("retire-gai.example", 443, timeout=2.0)
    with hb._DNS_CACHE_LOCK:
        assert (("retire-gai.example", 443), 0, socket.SOCK_STREAM) not in hb._DNS_LAST_GOOD

    # t=35: negative gaierror TTL (3s) expired; subsequent lookup times out and MUST NOT resurrect t=0 address.
    now[0] += 4.0
    hang_gate = threading.Event()
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, family=0, type=0, proto=0, flags=0: (hang_gate.wait(timeout=3.0), list(good_addr))[1],
    )
    try:
        with pytest.raises(TimeoutError):
            hb._resolve_addrinfos_bounded("retire-gai.example", 443, timeout=0.05)
    finally:
        hang_gate.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_direct_getaddrinfo_timeout_error_serves_stale_twice_without_negative_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v2 Finding 6: When socket.getaddrinfo raises TimeoutError directly twice in a row with warm _DNS_LAST_GOOD, both calls serve stale fallback without negative caching."""
    hb.invalidate_dns_cache()
    now = [6_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, family=0, type=0, proto=0, flags=0: list(good_addr))
    assert hb._resolve_addrinfos_bounded("direct-timeout.example", 443, timeout=2.0) == good_addr

    now[0] += 60.0
    calls = {"n": 0}

    def _raising_timeout_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        calls["n"] += 1
        raise TimeoutError("os resolver timed out")

    monkeypatch.setattr(socket, "getaddrinfo", _raising_timeout_getaddrinfo)
    try:
        assert hb._resolve_addrinfos_bounded("direct-timeout.example", 443, timeout=2.0) == good_addr
        now[0] += 0.5  # Within 3.0s negative TTL window
        assert hb._resolve_addrinfos_bounded("direct-timeout.example", 443, timeout=2.0) == good_addr
        assert calls["n"] == 2
        with hb._DNS_CACHE_LOCK:
            assert (("direct-timeout.example", 443), 0, socket.SOCK_STREAM) not in hb._DNS_CACHE
    finally:
        hb.invalidate_dns_cache()


def test_stale_warn_last_is_lru_capped_at_256_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex v2 Finding 7: _DNS_STALE_WARN_LAST is an OrderedDict capped at _DNS_CACHE_MAX_ENTRIES (256) with LRU eviction."""
    hb.invalidate_dns_cache()
    now = [7_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    assert isinstance(hb._DNS_STALE_WARN_LAST, OrderedDict)
    good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]

    total_hosts = hb._DNS_CACHE_MAX_ENTRIES + 14
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, family=0, type=0, proto=0, flags=0: list(good_addr))
    # Seed last-good entries in batches or note _DNS_LAST_GOOD itself is capped at 256:
    # resolve + stale-timeout each host sequentially so _DNS_STALE_WARN_LAST sees > 256 distinct keys.
    for idx in range(total_hosts):
        host = f"warn-cap-{idx}.example"
        now[0] = 7_000.0
        monkeypatch.setattr(
            socket, "getaddrinfo", lambda h, p, family=0, type=0, proto=0, flags=0: list(good_addr)
        )
        assert hb._resolve_addrinfos_bounded(host, 443, timeout=2.0) == good_addr
        now[0] = 7_060.0
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda h, p, family=0, type=0, proto=0, flags=0: (_ for _ in ()).throw(TimeoutError("timeout")),
        )
        assert hb._resolve_addrinfos_bounded(host, 443, timeout=2.0) == good_addr

    with hb._DNS_CACHE_LOCK:
        assert len(hb._DNS_STALE_WARN_LAST) == hb._DNS_CACHE_MAX_ENTRIES
        assert ("warn-cap-0.example", 0, socket.SOCK_STREAM) not in hb._DNS_STALE_WARN_LAST
        assert (f"warn-cap-{total_hosts - 1}.example", 0, socket.SOCK_STREAM) in hb._DNS_STALE_WARN_LAST
    hb.invalidate_dns_cache()


def test_repeated_stale_timeouts_on_one_blocked_host_cap_workers_and_preserve_healthy_host_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v4 A2-B2: Repeated stale refreshes on one blocked hostname cap unfinished workers at <=2 and never starve healthy hosts."""
    hb.invalidate_dns_cache()
    now = [8_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    blocked_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]
    healthy_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.51.100.42", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, family=0, type=0, proto=0, flags=0: list(blocked_addr))
    assert hb._resolve_addrinfos_bounded("blocked.example", 443, timeout=2.0) == blocked_addr

    now[0] += 60.0
    unblock_gate = threading.Event()
    stats_lock = threading.Lock()
    stats = {"blocked_active": 0, "max_blocked_active": 0, "healthy_calls": 0}

    def _selective_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if host == "blocked.example":
            with stats_lock:
                stats["blocked_active"] += 1
                stats["max_blocked_active"] = max(stats["max_blocked_active"], stats["blocked_active"])
            try:
                unblock_gate.wait(timeout=5.0)
                return list(blocked_addr)
            finally:
                with stats_lock:
                    stats["blocked_active"] -= 1
        with stats_lock:
            stats["healthy_calls"] += 1
        return list(healthy_addr)

    monkeypatch.setattr(socket, "getaddrinfo", _selective_getaddrinfo)
    try:
        for _ in range(10):
            now[0] += 0.05
            assert hb._resolve_addrinfos_bounded("blocked.example", 443, timeout=0.025) == blocked_addr

        assert hb._resolve_addrinfos_bounded("healthy.example", 443, timeout=2.0) == healthy_addr
        with stats_lock:
            assert stats["healthy_calls"] == 1
            assert stats["max_blocked_active"] <= 2
    finally:
        unblock_gate.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_retired_unsuperseded_flight_definitive_gaierror_evicts_last_good(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v4 A2-B3: When a short waiter retires a flight for stale fallback and the coalesced long waiter receives definitive gaierror, _DNS_LAST_GOOD is evicted."""
    hb.invalidate_dns_cache()
    now = [8_500.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, family=0, type=0, proto=0, flags=0: list(good_addr))
    assert hb._resolve_addrinfos_bounded("coalesce-retire.example", 443, timeout=2.0) == good_addr

    now[0] += 31.0
    in_resolver = threading.Event()
    emit_gaierror = threading.Event()

    def _delayed_gaierror(host, port, family=0, type=0, proto=0, flags=0):
        in_resolver.set()
        emit_gaierror.wait(timeout=5.0)
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _delayed_gaierror)

    long_err: list[BaseException] = []

    def _long_waiter() -> None:
        try:
            hb._resolve_addrinfos_bounded("coalesce-retire.example", 443, timeout=3.0)
        except BaseException as exc:
            long_err.append(exc)

    t_long = threading.Thread(target=_long_waiter)
    t_long.start()
    try:
        assert in_resolver.wait(timeout=3.0)
        # Short waiter coalesces onto the flight, times out, retires the flight, and receives stale fallback.
        assert hb._resolve_addrinfos_bounded("coalesce-retire.example", 443, timeout=0.03) == good_addr

        # Now the unsuperseded flight finishes with authoritative EAI_NONAME.
        emit_gaierror.set()
        t_long.join(timeout=3.0)
        _wait_for_dns_pool_idle()

        assert len(long_err) == 1 and isinstance(long_err[0], socket.gaierror)
        with hb._DNS_CACHE_LOCK:
            assert (("coalesce-retire.example", 443), 0, socket.SOCK_STREAM) not in hb._DNS_LAST_GOOD

        # t=35: past 3.0s negative TTL, direct TimeoutError MUST NOT resurrect the deleted t=0 address.
        now[0] += 4.0
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda h, p, family=0, type=0, proto=0, flags=0: (_ for _ in ()).throw(TimeoutError("timeout")),
        )
        with pytest.raises(TimeoutError):
            hb._resolve_addrinfos_bounded("coalesce-retire.example", 443, timeout=2.0)
    finally:
        emit_gaierror.set()
        t_long.join(timeout=3.0)
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


@pytest.mark.parametrize("worker_locks_first", [True, False])
def test_post_timeout_recheck_preserves_definitive_gaierror_across_both_lock_orders(
    monkeypatch: pytest.MonkeyPatch,
    worker_locks_first: bool,
) -> None:
    """Codex v4 A2-B4: Definitive socket.gaierror is preserved in _DNS_CACHE across both post-timeout lock acquisition orders (Worker->Waiter and Waiter->Worker)."""
    hb.invalidate_dns_cache()
    now = [9_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    in_resolver = threading.Event()
    raise_gai = threading.Event()
    calls = {"n": 0}

    def _controlled_gaierror(host, port, family=0, type=0, proto=0, flags=0):
        calls["n"] += 1
        in_resolver.set()
        raise_gai.wait(timeout=5.0)
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _controlled_gaierror)

    if worker_locks_first:
        orig_handle_timeout = hb._handle_dns_timeout

        def _worker_first_handle_timeout(*args, **kwargs):
            assert in_resolver.wait(timeout=3.0)
            raise_gai.set()
            _wait_for_dns_pool_idle()
            return orig_handle_timeout(*args, **kwargs)

        monkeypatch.setattr(hb, "_handle_dns_timeout", _worker_first_handle_timeout)

    try:
        if worker_locks_first:
            # Order 1 (Worker -> Waiter): Waiter sees fresh gaierror in post-timeout recheck and raises gaierror directly.
            with pytest.raises(socket.gaierror):
                hb._resolve_addrinfos_bounded("race-gai.example", 443, timeout=0.03)
        else:
            # Order 2 (Waiter -> Worker): Waiter acquires lock first and raises TimeoutError, then Worker publishes gaierror over it.
            with pytest.raises(TimeoutError):
                hb._resolve_addrinfos_bounded("race-gai.example", 443, timeout=0.03)
            assert in_resolver.wait(timeout=3.0)
            raise_gai.set()
            _wait_for_dns_pool_idle()

        # In BOTH orders, _DNS_CACHE now holds definitive socket.gaierror (0 extra OS lookups within 3.0s).
        now[0] += 0.5
        with pytest.raises(socket.gaierror):
            hb._resolve_addrinfos_bounded("race-gai.example", 443, timeout=2.0)
        assert calls["n"] == 1
    finally:
        raise_gai.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


@pytest.mark.parametrize("late_outcome", ["gaierror", "positive"])
def test_retired_flight_completion_ownership_survives_256_unrelated_evictions(
    monkeypatch: pytest.MonkeyPatch,
    late_outcome: str,
) -> None:
    """Codex v6 A2-B3: Unsuperseded retired flight preserves completion ownership even after >256 unrelated lookups overflow all 256-cap LRUs."""
    hb.invalidate_dns_cache()
    now = [10_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    initial_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]
    updated_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.1.79", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, family=0, type=0, proto=0, flags=0: list(initial_addr))
    assert hb._resolve_addrinfos_bounded("pinned-retire.example", 443, timeout=2.0) == initial_addr

    now[0] += 31.0
    in_resolver = threading.Event()
    finish_retired = threading.Event()

    def _router_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if host == "pinned-retire.example":
            in_resolver.set()
            finish_retired.wait(timeout=5.0)
            if late_outcome == "gaierror":
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            return list(updated_addr)
        if str(host).startswith("unrelated-neg-"):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return list(initial_addr)

    monkeypatch.setattr(socket, "getaddrinfo", _router_getaddrinfo)
    try:
        # Retire the blocked refresh via a short timeout and serve stale initial_addr.
        assert hb._resolve_addrinfos_bounded("pinned-retire.example", 443, timeout=0.03) == initial_addr
        assert in_resolver.wait(timeout=3.0)

        # Overflow _DNS_KEY_SEQ (256 cap) with 256 unrelated EAI_NONAME lookups (which do not touch _DNS_LAST_GOOD).
        for idx in range(hb._DNS_CACHE_MAX_ENTRIES):
            with pytest.raises(socket.gaierror):
                hb._resolve_addrinfos_bounded(f"unrelated-neg-{idx}.example", 443, timeout=2.0)

        # Release the original unsuperseded worker.
        finish_retired.set()
        _wait_for_dns_pool_idle()

        key = (("pinned-retire.example", 443), 0, socket.SOCK_STREAM)
        if late_outcome == "gaierror":
            with hb._DNS_CACHE_LOCK:
                assert key not in hb._DNS_LAST_GOOD
            now[0] += 4.0
            monkeypatch.setattr(
                socket,
                "getaddrinfo",
                lambda h, p, family=0, type=0, proto=0, flags=0: (_ for _ in ()).throw(TimeoutError("timeout")),
            )
            with pytest.raises(TimeoutError):
                hb._resolve_addrinfos_bounded("pinned-retire.example", 443, timeout=2.0)
        else:
            # Must hit late-warmed _DNS_CACHE and _DNS_LAST_GOOD directly with zero additional getaddrinfo calls.
            with hb._DNS_CACHE_LOCK:
                assert key in hb._DNS_CACHE and hb._DNS_CACHE[key][1] is True
                assert hb._DNS_LAST_GOOD[key][1] == tuple(updated_addr)
            monkeypatch.setattr(
                socket,
                "getaddrinfo",
                lambda h, p, family=0, type=0, proto=0, flags=0: (_ for _ in ()).throw(
                    AssertionError("expected late-warmed positive cache hit")
                ),
            )
            assert hb._resolve_addrinfos_bounded("pinned-retire.example", 443, timeout=2.0) == updated_addr
    finally:
        finish_retired.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()


def test_cold_retry_preserves_usable_late_success_from_first_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex v6 A2-B5 + v8 A1-H7: Submitting a cold retry lookup F2 does not discard F1's late success when F2 has published no answer yet."""
    hb.invalidate_dns_cache()
    now = [11_000.0]
    monkeypatch.setattr(hb, "_DNS_CACHE_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(hb, "_dns_clock", lambda: now[0], raising=False)

    f1_started = threading.Event()
    f1_release = threading.Event()
    f1_published = threading.Event()
    f2_started = threading.Event()
    count_lock = threading.Lock()
    calls = {"n": 0}
    good_addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]

    orig_finish = hb._finish_dns_flight

    def _signaling_finish(cache_key, flight, res, os_err) -> None:
        orig_finish(cache_key, flight, res, os_err)
        if res is not None:
            f1_published.set()

    monkeypatch.setattr(hb, "_finish_dns_flight", _signaling_finish)

    def _f1_late_success_after_f2_starts(host, port, family=0, type=0, proto=0, flags=0):
        with count_lock:
            calls["n"] += 1
            call_no = calls["n"]
        if call_no == 1:
            f1_started.set()
            f1_release.wait(timeout=5.0)
            return list(good_addr)
        f2_started.set()
        assert f1_published.wait(timeout=5.0)
        raise TimeoutError("f2 slow retransmit")

    monkeypatch.setattr(socket, "getaddrinfo", _f1_late_success_after_f2_starts)
    try:
        # 1. Cold lookup F1 times out.
        with pytest.raises(TimeoutError):
            hb._resolve_addrinfos_bounded("cold-retry.example", 443, timeout=0.04)
        assert f1_started.wait(timeout=3.0)

        # 2. Retry clears negative timeout entry and launches F2.
        now[0] += 0.25
        assert hb.clear_dns_timeout_negative_cache("cold-retry.example") == 1

        retry_result: list[list[tuple]] = []
        retry_err: list[BaseException] = []

        def _run_retry() -> None:
            try:
                retry_result.append(hb._resolve_addrinfos_bounded("cold-retry.example", 443, timeout=3.0))
            except BaseException as exc:
                retry_err.append(exc)

        t_retry = threading.Thread(target=_run_retry)
        t_retry.start()
        assert f2_started.wait(timeout=3.0)

        # 3. F1 completes positively AFTER F2 started; F2 deterministically waits for f1_published before timing out.
        f1_release.set()
        t_retry.join(timeout=3.0)

        assert retry_err == []
        assert retry_result == [good_addr]
        key = (("cold-retry.example", 443), 0, socket.SOCK_STREAM)
        with hb._DNS_CACHE_LOCK:
            assert key in hb._DNS_CACHE and hb._DNS_CACHE[key][1] is True
            assert key in hb._DNS_LAST_GOOD and hb._DNS_LAST_GOOD[key][1] == tuple(good_addr)
    finally:
        f1_release.set()
        f1_published.set()
        _wait_for_dns_pool_idle()
        hb.invalidate_dns_cache()
