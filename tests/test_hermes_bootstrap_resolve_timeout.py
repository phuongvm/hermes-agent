"""Regression tests for bounded Happy-Eyeballs DNS resolution, TTL caching, event-loop sync-DNS warnings,
and the AST gate forbidding direct sync httpx calls inside async def handlers (Task 8.2).
"""

from __future__ import annotations

import ast
import asyncio
import logging
import socket
import threading
import time
from pathlib import Path

import pytest

import hermes_bootstrap as hb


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


def _wait_for_dns_pool_idle(timeout_s: float = 2.0) -> None:
    deadline = time.perf_counter() + timeout_s
    pool = hb._DNS_RESOLVER_POOL
    while time.perf_counter() < deadline:
        with pool._lock:
            if pool._idle >= pool._workers:
                return
        time.sleep(0.005)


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
    hang_gate = threading.Event()
    calls = {"n": 0}

    def _hung_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        calls["n"] += 1
        hang_gate.wait(timeout=2.0)
        return list(good_addr)

    monkeypatch.setattr(socket, "getaddrinfo", _hung_getaddrinfo)
    try:
        with pytest.raises(TimeoutError) as exc_first:
            hb._resolve_addrinfos_bounded("Relay.Example.", 443, timeout=0.05)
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
    count_lock = threading.Lock()
    calls = {"n": 0}
    expected = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.0.79", 443))]

    def _slow_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        with count_lock:
            calls["n"] += 1
        started.set()
        release.wait(timeout=2.0)
        return list(expected)

    monkeypatch.setattr(socket, "getaddrinfo", _slow_getaddrinfo)

    results: list[list[tuple]] = []
    errors: list[BaseException] = []
    res_lock = threading.Lock()

    def _caller() -> None:
        try:
            out = hb._resolve_addrinfos_bounded("coalesce.example", 443, timeout=2.0)
            with res_lock:
                results.append(out)
        except BaseException as exc:
            with res_lock:
                errors.append(exc)

    t1 = threading.Thread(target=_caller)
    t1.start()
    assert started.wait(timeout=1.5), "First lookup did not start"

    peers = [threading.Thread(target=_caller) for _ in range(3)]
    for t in peers:
        t.start()
    # Give peer threads a moment to join _DNS_IN_FLIGHT before releasing getaddrinfo.
    time.sleep(0.03)
    release.set()

    t1.join(timeout=2.0)
    for t in peers:
        t.join(timeout=2.0)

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
        assert started.is_set()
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
        assert started.is_set()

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
