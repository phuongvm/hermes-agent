"""Unit tests for hermes_cli.swr_cache.SingleflightSWRCache (Task 3.1)."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from hermes_cli.swr_cache import SingleflightSWRCache


def test_fresh_hit_samples_clock_once_and_returns_defensive_copies():
    clock_reads = []
    now = [100.0]

    def clock():
        clock_reads.append(now[0])
        return now[0]

    calls = 0
    cache = SingleflightSWRCache(name="test-fresh", ttl_s=5.0, max_stale_s=30.0, clock=clock)
    try:
        def compute(_cancel):
            nonlocal calls
            calls += 1
            return {"items": [{"id": "a"}]}

        first = cache.get_or_compute("k1", compute)
        # Cold miss samples clock twice: once at lookup, once at store
        assert len(clock_reads) == 2
        assert calls == 1
        first["items"][0]["id"] = "mutated"

        clock_reads.clear()
        now[0] = 104.0
        second = cache.get_or_compute("k1", compute)
        # Fresh hit samples clock once
        assert len(clock_reads) == 1
        assert calls == 1
        assert second == {"items": [{"id": "a"}]}
    finally:
        cache.shutdown(wait=True, timeout_s=2.0)


def test_cold_burst_coalesces_per_key_and_distinct_keys_run_independently():
    cache = SingleflightSWRCache(name="test-coalesce", ttl_s=5.0, max_workers=2)
    entered_slow = threading.Event()
    release_slow = threading.Event()
    counts = {"slow": 0, "fast": 0}
    lock = threading.Lock()

    try:
        def compute_slow(_cancel):
            with lock:
                counts["slow"] += 1
            entered_slow.set()
            assert release_slow.wait(timeout=3.0)
            return {"key": "slow"}

        def compute_fast(_cancel):
            with lock:
                counts["fast"] += 1
            return {"key": "fast"}

        with ThreadPoolExecutor(max_workers=8) as pool:
            slow_futs = [pool.submit(cache.get_or_compute, "slow", compute_slow) for _ in range(6)]
            assert entered_slow.wait(timeout=2.0)

            # Distinct key does NOT block behind slow key's per-key lock
            t0 = time.perf_counter()
            fast_res = cache.get_or_compute("fast", compute_fast)
            fast_ms = (time.perf_counter() - t0) * 1000.0
            assert fast_res == {"key": "fast"}
            assert fast_ms < 500.0

            release_slow.set()
            slow_results = [f.result(timeout=3.0) for f in slow_futs]

        assert counts["slow"] == 1
        assert counts["fast"] == 1
        assert slow_results == [{"key": "slow"}] * 6
    finally:
        cache.shutdown(wait=True, timeout_s=2.0)


def test_stale_hit_serves_within_soft_deadline_and_completes_singleflight_refresh():
    now = [200.0]
    calls = []
    refresh_entered = threading.Event()
    refresh_release = threading.Event()
    cache = SingleflightSWRCache(
        name="test-swr",
        ttl_s=5.0,
        swr_soft_deadline_s=0.08,
        max_stale_s=30.0,
        clock=lambda: now[0],
    )
    try:
        def compute(_cancel):
            calls.append(1)
            if len(calls) > 1:
                refresh_entered.set()
                assert refresh_release.wait(timeout=3.0)
                return {"v": 2}
            return {"v": 1}

        assert cache.get_or_compute("k", compute) == {"v": 1}
        assert len(calls) == 1

        now[0] = 206.0  # stale (5.0 < 6.0 <= 30.0)
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(cache.get_or_compute, "k", compute) for _ in range(4)]
            assert refresh_entered.wait(timeout=2.0)
            stale_results = [f.result(timeout=2.0) for f in futs]
        elapsed = time.perf_counter() - t0

        assert elapsed < 0.35
        assert stale_results == [{"v": 1}] * 4
        assert len(calls) == 2

        refresh_release.set()
        assert cache.wait_idle(timeout_s=2.0)
        assert cache.get_or_compute("k", compute) == {"v": 2}
        assert len(calls) == 2
    finally:
        refresh_release.set()
        cache.shutdown(wait=True, timeout_s=2.0)


def test_should_cache_false_and_exceptions_preserve_stale_without_resetting_timestamp():
    now = [300.0]
    mode = ["ok-v1"]
    calls = 0
    cache = SingleflightSWRCache(
        name="test-errors",
        ttl_s=5.0,
        swr_soft_deadline_s=0.5,
        max_stale_s=30.0,
        clock=lambda: now[0],
    )
    should_cache = lambda r: not r.get("errors")
    try:
        def compute(_cancel):
            nonlocal calls
            calls += 1
            if mode[0] == "cold-err":
                return {"errors": ["db locked"], "rows": []}
            if mode[0] == "ok-v1":
                return {"errors": [], "rows": ["r1"]}
            if mode[0] == "stale-err":
                return {"errors": ["transient"], "rows": []}
            if mode[0] == "stale-exc":
                raise RuntimeError("boom")
            return {"errors": [], "rows": ["r2"]}

        # Cold non-cacheable result is returned once and NOT cached
        mode[0] = "cold-err"
        cold_err = cache.get_or_compute("k", compute, should_cache=should_cache)
        assert cold_err["errors"] == ["db locked"]
        mode[0] = "ok-v1"
        assert cache.get_or_compute("k", compute, should_cache=should_cache) == {"errors": [], "rows": ["r1"]}
        assert calls == 2

        # Stale refresh returning errors retains prior clean value and does NOT reset ts=300.0
        now[0] = 310.0
        mode[0] = "stale-err"
        assert cache.get_or_compute("k", compute, should_cache=should_cache) == {"errors": [], "rows": ["r1"]}

        # Stale refresh raising exception also retains prior clean value without resetting ts=300.0
        now[0] = 325.0
        mode[0] = "stale-exc"
        assert cache.get_or_compute("k", compute, should_cache=should_cache) == {"errors": [], "rows": ["r1"]}

        # Past max_stale_s (331.0 - 300.0 = 31.0 > 30.0): entry is evicted -> cold miss
        now[0] = 331.0
        with pytest.raises(RuntimeError, match="boom"):
            cache.get_or_compute("k", compute, should_cache=should_cache)
    finally:
        cache.shutdown(wait=True, timeout_s=2.0)


def test_cold_timeout_and_invalidation_enforce_no_replacement_while_running():
    cache = SingleflightSWRCache(
        name="test-timeout-inval",
        ttl_s=5.0,
        cold_timeout_s=0.08,
        max_workers=2,
    )
    active_for_key = 0
    max_active_for_key = 0
    lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    second_started = threading.Event()
    runs = []

    try:
        def slow_compute(cancel_event):
            nonlocal active_for_key, max_active_for_key
            with lock:
                active_for_key += 1
                max_active_for_key = max(max_active_for_key, active_for_key)
                run_no = len(runs) + 1
                runs.append(run_no)
            try:
                if run_no == 1:
                    entered.set()
                    release.wait(timeout=2.0)
                return {"run": run_no, "cancelled": cancel_event.is_set()}
            finally:
                with lock:
                    active_for_key -= 1

        with pytest.raises(TimeoutError, match="cold timeout"):
            cache.get_or_compute(
                "k",
                slow_compute,
                cold_timeout_error=lambda: TimeoutError("cold timeout"),
            )
        assert entered.is_set()

        # Worker 1 is still running; start a second caller and verify no second worker starts until release
        t_res = {}

        def second_caller():
            second_started.set()
            t_res["val"] = cache.get_or_compute(
                "k",
                slow_compute,
                cold_timeout_s=2.0,
                cold_timeout_error=lambda: TimeoutError("cold timeout 2"),
            )

        t = threading.Thread(target=second_caller)
        t.start()
        assert second_started.wait(timeout=1.0)
        time.sleep(0)  # yield to let second_caller reach entry.cond.wait
        assert max_active_for_key == 1
        release.set()
        t.join(timeout=2.0)
        assert max_active_for_key == 1
        assert t_res["val"] == {"run": 2, "cancelled": False}

        # Invalidate removes cached value
        assert cache.invalidate("k") >= 1
    finally:
        release.set()
        cache.shutdown(wait=True, timeout_s=2.0)


def test_lru_max_entries_evicts_oldest_inactive_entry():
    cache = SingleflightSWRCache(name="test-lru", ttl_s=10.0, max_entries=3)
    calls = []
    try:
        for k in ("k1", "k2", "k3"):
            cache.get_or_compute(k, lambda _c, k=k: calls.append(k) or k)
        # Touch k1 so k2 becomes least-recently-used
        assert cache.get_or_compute("k1", lambda _c: calls.append("k1-again") or "k1") == "k1"
        cache.get_or_compute("k4", lambda _c: calls.append("k4") or "k4")

        # k1, k3, k4 are warm; k2 was evicted and must recompute
        assert cache.get_or_compute("k1", lambda _c: calls.append("k1-miss") or "k1") == "k1"
        assert cache.get_or_compute("k2", lambda _c: calls.append("k2-miss") or "k2") == "k2"
        assert "k1-miss" not in calls
        assert "k2-miss" in calls
    finally:
        cache.shutdown(wait=True, timeout_s=2.0)


def test_max_stale_cutoff_enforced_after_soft_deadline_and_joins_inflight_refresh():
    now = [0.0]
    call_times: list[float] = []
    refresh_entered = threading.Event()
    refresh_release = threading.Event()
    cache = SingleflightSWRCache(
        name="test-hard-max-stale",
        ttl_s=4.0,
        swr_soft_deadline_s=0.06,
        max_stale_s=30.0,
        cold_timeout_s=5.0,
        clock=lambda: now[0],
    )
    try:
        def compute(_cancel):
            call_times.append(now[0])
            idx = len(call_times)
            if idx >= 2:
                refresh_entered.set()
                assert refresh_release.wait(timeout=3.0)
            return {"v": idx}

        # 1) Prime at t=0.0 -> {"v": 1}
        assert cache.get_or_compute("k", compute) == {"v": 1}
        assert call_times == [0.0]

        # 2) Caller A enters at t=29.9 (<= 30.0s); clock advances to 30.2 (> 30.0s)
        #    during soft-deadline wait, and Caller B joins at t=30.2.
        #    Neither caller may receive the >30s snapshot {"v": 1}; both join the single refresh.
        now[0] = 29.9
        with ThreadPoolExecutor(max_workers=4) as pool:
            fut_a = pool.submit(cache.get_or_compute, "k", compute)
            assert refresh_entered.wait(timeout=2.0)
            now[0] = 30.2
            fut_b = pool.submit(cache.get_or_compute, "k", compute)
            time.sleep(0.12)
            assert not fut_a.done(), "Caller past 30s hard cutoff after soft deadline must not return expired snapshot"
            assert not fut_b.done(), "Late caller joining at t=30.2s must not return expired snapshot"
            refresh_release.set()
            assert fut_a.result(timeout=2.0) == {"v": 2}
            assert fut_b.result(timeout=2.0) == {"v": 2}
        assert call_times == [0.0, 29.9]
    finally:
        refresh_release.set()
        cache.shutdown(wait=True, timeout_s=2.0)
