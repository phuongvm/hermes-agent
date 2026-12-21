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
