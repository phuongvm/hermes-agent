"""Tests for Gateway WebSocket write-stall attribution, post-stall drain telemetry,
atomic in-flight backpressure caps, non-blocking global broadcasts, and the shared
event-loop lag monitor seam (`fix-issue-20261128-gateway-ws-write-stalled`).
"""

from __future__ import annotations

import asyncio
import gc
import inspect
import logging
import re
import threading
import time
import weakref
from pathlib import Path

import pytest

from tests.waiting import async_wait_until, wait_until
from tui_gateway import ws as ws_mod


WORKTREE_ROOT = Path(__file__).resolve().parents[2]


def test_loop_lag_worktree_module_isolation() -> None:
    """Ensure pytest imports tui_gateway.ws from the isolated worktree, not primary checkout."""
    assert Path(ws_mod.__file__).resolve().is_relative_to(WORKTREE_ROOT)


def test_loop_lag_unmonitored_snapshot_and_live_stall_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Scenario: Event-loop stall triggers lag warning and exposes live tick age."""
    assert ws_mod.get_loop_lag_snapshot(None) == {
        "monitored": False,
        "loop_tick_age_s": None,
        "last_lag_s": 0.0,
        "max_lag_s": 0.0,
        "stall_count": 0,
    }

    loop = asyncio.new_event_loop()
    loop_ready = threading.Event()
    stall_entered = threading.Event()
    release_stall = threading.Event()

    def _run_loop() -> None:
        asyncio.set_event_loop(loop)
        loop.call_soon(loop_ready.set)
        loop.run_forever()

    thread = threading.Thread(target=_run_loop, name="test-lag-loop", daemon=True)
    thread.start()
    assert loop_ready.wait(timeout=2.0)

    log = logging.getLogger("test.loop_lag")
    caplog.set_level(logging.WARNING, logger="test.loop_lag")
    stop_handle = None
    try:
        assert ws_mod.get_loop_lag_snapshot(loop)["monitored"] is False

        async def _install() -> object:
            return ws_mod.install_loop_lag_monitor(
                loop, logger=log, interval_s=0.05, stall_threshold_s=0.1,
            )

        stop_handle = asyncio.run_coroutine_threadsafe(_install(), loop).result(timeout=2.0)
        snap0 = ws_mod.get_loop_lag_snapshot(loop)
        assert snap0["monitored"] is True
        assert snap0["stall_count"] == 0

        def _block_loop() -> None:
            stall_entered.set()
            release_stall.wait(timeout=2.0)

        loop.call_soon_threadsafe(_block_loop)
        assert stall_entered.wait(timeout=2.0)

        # Wait on condition (not wall-clock sleep) until live tick age exceeds threshold + interval
        wait_until(
            lambda: (ws_mod.get_loop_lag_snapshot(loop)["loop_tick_age_s"] or 0.0) >= 0.16,
            timeout=2.0,
            what="loop_tick_age_s >= 0.16 while event loop is stalled",
        )
        mid_snap = ws_mod.get_loop_lag_snapshot(loop)
        assert mid_snap["monitored"] is True
        assert mid_snap["loop_tick_age_s"] is not None
        assert mid_snap["loop_tick_age_s"] >= 0.1

        release_stall.set()
        wait_until(
            lambda: ws_mod.get_loop_lag_snapshot(loop)["stall_count"] >= 1,
            timeout=2.0,
            what="overdue call_later stall tick to fire",
        )

        after_snap = ws_mod.get_loop_lag_snapshot(loop)
        assert after_snap["stall_count"] >= 1
        assert after_snap["max_lag_s"] >= 0.1
        assert any(
            re.search(r"event loop stalled \d+\.\ds \(GIL pressure suspected\)", rec.getMessage())
            for rec in caplog.records
            if rec.levelno == logging.WARNING
        ), f"Expected stall warning, got {[r.getMessage() for r in caplog.records]}"
    finally:
        if callable(stop_handle):
            stop_handle()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2.0)
        loop.close()


def test_loop_lag_idempotent_stop_and_weakref_cleanup() -> None:
    """Scenario: Repeated installation on the same loop is idempotent, cleanly stoppable, and GC-safe."""
    async def _scenario() -> None:
        loop = asyncio.get_running_loop()
        stop1 = ws_mod.install_loop_lag_monitor(loop, interval_s=0.05, stall_threshold_s=5.0)
        stop2 = ws_mod.install_loop_lag_monitor(loop, interval_s=0.05, stall_threshold_s=5.0)
        assert stop1 is stop2
        assert ws_mod.get_loop_lag_snapshot(loop)["monitored"] is True

        # Only one monitor timer handle exists for this loop
        mon = ws_mod._loop_lag_monitors.get(loop)
        assert mon is not None
        first_handle = mon.handle
        assert first_handle is not None and not first_handle.cancelled()

        stop1()
        assert first_handle.cancelled()
        assert ws_mod.get_loop_lag_snapshot(loop)["monitored"] is False
        # Idempotent second stop
        stop2()

        # Re-installing after stop starts a fresh monitor cleanly
        stop3 = ws_mod.install_loop_lag_monitor(loop, interval_s=0.05, stall_threshold_s=5.0)
        assert ws_mod.get_loop_lag_snapshot(loop)["monitored"] is True
        stop3()
        assert ws_mod.get_loop_lag_snapshot(loop)["monitored"] is False

    asyncio.run(_scenario())

    # Ephemeral loop WeakKeyDictionary GC proof
    def _make_ephemeral_monitored_loop() -> weakref.ReferenceType[asyncio.AbstractEventLoop]:
        ephemeral = asyncio.new_event_loop()
        ws_mod.install_loop_lag_monitor(ephemeral, interval_s=10.0, stall_threshold_s=20.0)
        ephemeral.close()
        return weakref.ref(ephemeral)

    loop_ref = _make_ephemeral_monitored_loop()
    gc.collect()
    assert loop_ref() is None


def test_loop_lag_gateway_and_dashboard_adapters_wired(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario: Gateway startup (_start_loop_heartbeat_task / _stop_loop_liveness_guards) and
    Dashboard startup (hermes_cli/web_server.py) both wire install_loop_lag_monitor."""
    from gateway.run import GatewayRunner
    from hermes_cli import web_server

    async def _gateway_scenario() -> None:
        loop = asyncio.get_running_loop()
        runner = GatewayRunner.__new__(GatewayRunner)
        runner._running = True
        runner._background_tasks = set()
        runner._loop_heartbeat_task = None
        runner._gateway_started_at = time.time()

        runner._start_loop_heartbeat_task()
        await asyncio.sleep(0)
        try:
            snap = ws_mod.get_loop_lag_snapshot(loop)
            assert snap["monitored"] is True
            #Repeated call does not duplicate timer or break scale-to-zero idle check
            runner._start_loop_heartbeat_task()
            assert runner._scale_to_zero_has_live_background_work() is False
        finally:
            runner._stop_loop_liveness_guards()
            if runner._loop_heartbeat_task is not None:
                await asyncio.gather(runner._loop_heartbeat_task, return_exceptions=True)

        assert ws_mod.get_loop_lag_snapshot(loop)["monitored"] is False

    asyncio.run(_gateway_scenario())

    # Verify web_server startup uses install_loop_lag_monitor (2.0s / 5.0s) rather than private closure
    src = inspect.getsource(web_server)
    assert "install_loop_lag_monitor(" in src
    assert "def _loop_heartbeat(" not in src


# ── Task 1.2: 3-Stage Stall Attribution, Post-Stall Drain Telemetry & Diagnostics ──


def _start_background_loop(name: str = "test-ws-loop") -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _runner() -> None:
        asyncio.set_event_loop(loop)
        loop.call_soon(ready.set)
        loop.run_forever()

    thread = threading.Thread(target=_runner, name=name, daemon=True)
    thread.start()
    assert ready.wait(timeout=2.0)
    return loop, thread


def _stop_background_loop(loop: asyncio.AbstractEventLoop, thread: threading.Thread) -> None:
    if not loop.is_closed():
        async def _cancel_all() -> None:
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(_cancel_all(), loop).result(timeout=1.5)
        except Exception:
            pass
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
        thread.join(timeout=2.0)
        if not loop.is_closed():
            loop.close()


def _wait_until(pred, timeout: float = 2.0) -> bool:
    wait_until(pred, timeout=timeout)
    return True


def test_stall_stage_loop_queued_and_secret_non_leakage(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario: Event loop stalled before scheduled send coroutine enters the loop (`stage=loop_queued`),
    preserving live connection (`closed == False`), never leaking payload secrets, and logging INFO drain."""
    import json

    monkeypatch.setattr(ws_mod, "_WS_WRITE_TIMEOUT_S", 0.05)
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")

    sent: list[dict] = []

    class _FastWS:
        async def send_text(self, payload: str) -> None:
            sent.append(json.loads(payload))

    loop, loop_thread = _start_background_loop("ws-loop-queued")
    stop_lag = None
    try:
        stop_lag = asyncio.run_coroutine_threadsafe(_coro_install_lag(loop), loop).result(timeout=2.0)
        transport = ws_mod.WSTransport(_FastWS(), loop, peer="127.0.0.1:53849")

        block_entered = threading.Event()
        release_loop = threading.Event()

        def _freeze_loop() -> None:
            block_entered.set()
            release_loop.wait(timeout=2.0)

        loop.call_soon_threadsafe(_freeze_loop)
        assert block_entered.wait(timeout=2.0)
        wait_until(
            lambda: (ws_mod.get_loop_lag_snapshot(loop)["loop_tick_age_s"] or 0.0) >= 0.02,
            timeout=2.0,
            what="loop_tick_age_s >= 0.02 while loop is frozen",
        )

        write_result: list[bool] = []

        def _caller() -> None:
            ok = transport.write({
                "jsonrpc": "2.0",
                "method": "event",
                "params": {
                    "type": "tool.start",
                    "payload": {"secret": "SUPER_SECRET_HIDDEN_99", "token": "sk-secret-value"},
                },
            })
            write_result.append(ok)

        worker = threading.Thread(target=_caller, name="worker-stage-queued", daemon=True)
        worker.start()
        worker.join(timeout=2.0)
        assert not worker.is_alive()
        assert write_result == [True]
        assert transport.closed is False

        # Inspect warning while frame is still queued on the frozen loop
        slow_warnings = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.WARNING and "ws write slow" in rec.getMessage()
        ]
        assert len(slow_warnings) == 1
        warn_msg = slow_warnings[0]
        assert "stage=loop_queued" in warn_msg
        assert "peer=127.0.0.1:53849" in warn_msg
        assert "method=event" in warn_msg
        assert "event_type=tool.start" in warn_msg
        assert "batch_len=1" in warn_msg
        assert "batch_bytes=" in warn_msg
        assert "in_flight_batches=1" in warn_msg
        assert "in_flight_bytes=" in warn_msg
        assert "thread=worker-stage-queued" in warn_msg
        assert "loop_tick_age_s=" in warn_msg
        assert "frame left in flight" in warn_msg
        assert "SUPER_SECRET_HIDDEN_99" not in caplog.text
        assert "sk-secret-value" not in caplog.text

        mid_diag = transport.write_diagnostics()
        assert mid_diag["in_flight_batches"] == 1
        assert mid_diag["slow_writes"] == 1
        assert "SUPER_SECRET_HIDDEN_99" not in json.dumps(mid_diag)

        # Resume loop and verify post-stall drain telemetry
        release_loop.set()
        assert _wait_until(lambda: transport.write_diagnostics()["drained_after_stall"] == 1)

        diag = transport.write_diagnostics()
        assert diag["in_flight_batches"] == 0
        assert diag["in_flight_bytes"] == 0
        assert diag["drained_after_stall"] == 1
        assert diag["failed_after_stall"] == 0
        assert diag["max_drain_ms"] > 0
        trace = diag["recent_stalls"][0]
        assert trace["stage"] == "loop_queued"
        assert trace["outcome"] == "drained"
        assert trace["loop_wait_ms"] >= 0.0
        assert trace["lock_wait_ms"] >= 0.0
        assert trace["send_ms"] >= 0.0
        assert trace["total_ms"] >= trace["loop_wait_ms"]
        assert len(sent) == 1

        drain_infos = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.INFO and "ws write drained after stall" in rec.getMessage()
        ]
        assert len(drain_infos) == 1
        assert "peer=127.0.0.1:53849" in drain_infos[0]
        assert "method=event" in drain_infos[0]
        assert "event_type=tool.start" in drain_infos[0]
        assert "SUPER_SECRET_HIDDEN_99" not in caplog.text
    finally:
        if callable(stop_lag):
            stop_lag()
        _stop_background_loop(loop, loop_thread)


async def _coro_install_lag(loop: asyncio.AbstractEventLoop):
    return ws_mod.install_loop_lag_monitor(loop, interval_s=0.02, stall_threshold_s=5.0)


def test_stall_stage_sending_socket_and_waiting_send_lock(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenarios:
    1. Active socket send exceeds worker wait timeout before send deadline -> `stage=sending_socket`.
    2. Responsive loop parked behind writer lock contention -> `stage=waiting_send_lock` with `req_id=rpc-7`
       and `in_flight_batches>=2`."""
    import json

    monkeypatch.setattr(ws_mod, "_WS_WRITE_TIMEOUT_S", 0.05)
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")

    first_in_send = threading.Event()
    release_send = asyncio.Event()
    sent: list[dict] = []

    loop, loop_thread = _start_background_loop("ws-lock-and-send")

    class _GatedWS:
        def __init__(self) -> None:
            self.calls = 0

        async def send_text(self, payload: str) -> None:
            self.calls += 1
            if self.calls == 1:
                first_in_send.set()
                await release_send.wait()
            sent.append(json.loads(payload))

    try:
        transport = ws_mod.WSTransport(_GatedWS(), loop, peer="127.0.0.1:9001")

        res_a: list[bool] = []
        t_a = threading.Thread(
            target=lambda: res_a.append(
                transport.write({"jsonrpc": "2.0", "method": "event", "params": {"type": "tool.progress"}})
            ),
            name="worker-send-a",
            daemon=True,
        )
        t_a.start()
        assert first_in_send.wait(timeout=2.0)
        t_a.join(timeout=2.0)
        assert res_a == [True]
        assert transport.closed is False

        # Batch A is still inside send_text holding _send_lock; now send Batch B on responsive loop
        res_b: list[bool] = []
        t_b = threading.Thread(
            target=lambda: res_b.append(
                transport.write({"jsonrpc": "2.0", "id": "rpc-7", "result": {"ok": True, "secret": "HIDDEN_RPC"}})
            ),
            name="worker-lock-b",
            daemon=True,
        )
        t_b.start()
        t_b.join(timeout=2.0)
        assert res_b == [True]
        assert transport.closed is False

        warnings = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.WARNING and "ws write slow" in rec.getMessage()
        ]
        assert len(warnings) == 2
        assert "stage=sending_socket" in warnings[0]
        assert "thread=worker-send-a" in warnings[0]

        assert "stage=waiting_send_lock" in warnings[1]
        assert "req_id=rpc-7" in warnings[1]
        assert "method=response" in warnings[1]
        assert "thread=worker-lock-b" in warnings[1]
        in_flight_match = re.search(r"in_flight_batches=(\d+)", warnings[1])
        assert in_flight_match is not None and int(in_flight_match.group(1)) >= 2
        assert "HIDDEN_RPC" not in caplog.text

        # Unblock send_text and verify both batches drain cleanly
        loop.call_soon_threadsafe(release_send.set)
        assert _wait_until(lambda: transport.write_diagnostics()["drained_after_stall"] == 2)
        diag = transport.write_diagnostics()
        assert diag["in_flight_batches"] == 0
        assert diag["in_flight_bytes"] == 0
        assert len(sent) == 2
    finally:
        _stop_background_loop(loop, loop_thread)


def test_drain_telemetry_post_stall_failure_and_closed_outcomes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario: Timed-out write fails or observes closed==True before draining -> logs WARNING
    `ws write failed after stall`, increments `failed_after_stall`, and reaps exceptions cleanly."""
    monkeypatch.setattr(ws_mod, "_WS_WRITE_TIMEOUT_S", 0.04)
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")

    in_send = threading.Event()
    fail_now = asyncio.Event()
    loop, loop_thread = _start_background_loop("ws-fail-after-stall")

    class _FailingAfterStallWS:
        async def send_text(self, payload: str) -> None:
            in_send.set()
            await fail_now.wait()
            raise ConnectionResetError("peer reset after stall")

    try:
        transport = ws_mod.WSTransport(_FailingAfterStallWS(), loop, peer="127.0.0.1:9002")

        t1 = threading.Thread(
            target=lambda: transport.write({"jsonrpc": "2.0", "id": "r1", "result": {"ok": True}}),
            name="worker-f1",
            daemon=True,
        )
        t1.start()
        assert in_send.wait(timeout=2.0)
        t1.join(timeout=2.0)

        # Queue a second write behind _send_lock that also times out, then sees transport._closed == True
        t2 = threading.Thread(
            target=lambda: transport.write({"jsonrpc": "2.0", "id": "r2", "result": {"ok": True}}),
            name="worker-f2",
            daemon=True,
        )
        t2.start()
        t2.join(timeout=2.0)

        loop.call_soon_threadsafe(fail_now.set)
        assert _wait_until(lambda: transport.write_diagnostics()["failed_after_stall"] == 2)

        diag = transport.write_diagnostics()
        assert diag["slow_writes"] == 2
        assert diag["drained_after_stall"] == 0
        assert diag["failed_after_stall"] == 2
        assert diag["in_flight_batches"] == 0
        assert diag["in_flight_bytes"] == 0
        outcomes = [s["outcome"] for s in diag["recent_stalls"]]
        assert outcomes == ["failed", "closed"]

        fail_warns = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.WARNING and "ws write failed after stall" in rec.getMessage()
        ]
        assert len(fail_warns) == 2
    finally:
        _stop_background_loop(loop, loop_thread)

    # Also verify `cancelled` post-stall outcome when a timed-out write's future is cancelled
    caplog.clear()
    loop_c, thread_c = _start_background_loop("ws-cancel-after-stall")
    try:
        from agent import async_utils

        captured_c: list = []
        orig_sched_c = async_utils.safe_schedule_threadsafe
        monkeypatch.setattr(
            async_utils,
            "safe_schedule_threadsafe",
            lambda coro, lp, **kw: (captured_c.append(f := orig_sched_c(coro, lp, **kw)), f)[1],
        )
        frozen_c, unfreeze_c = threading.Event(), threading.Event()
        loop_c.call_soon_threadsafe(lambda: (frozen_c.set(), unfreeze_c.wait(timeout=2.0)))
        assert frozen_c.wait(timeout=2.0)

        tc = ws_mod.WSTransport(_FailingAfterStallWS(), loop_c, peer="127.0.0.1:9009")
        assert tc.write({"jsonrpc": "2.0", "id": "r-cancel", "result": {}}) is True
        assert len(captured_c) == 1
        captured_c[0].cancel()
        unfreeze_c.set()

        assert _wait_until(lambda: tc.write_diagnostics()["failed_after_stall"] == 1)
        diag_c = tc.write_diagnostics()
        assert diag_c["recent_stalls"][0]["outcome"] == "cancelled"
        assert diag_c["in_flight_batches"] == 0
        assert diag_c["in_flight_bytes"] == 0
        assert any(
            rec.levelno == logging.WARNING
            and "ws write failed after stall" in rec.getMessage()
            and "outcome=cancelled" in rec.getMessage()
            for rec in caplog.records
        )
    finally:
        _stop_background_loop(loop_c, thread_c)


def test_diagnostics_ring_buffer_bounded_at_32_and_handle_ws_summary(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario: Recent stall trace ring buffer retains at most 32 entries while preserving cumulative
    counters, and handle_ws logs stall/drain totals in `ws closed`."""
    import json
    from tui_gateway import server

    monkeypatch.setattr(ws_mod, "_WS_WRITE_TIMEOUT_S", 0.005)
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0)
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")

    loop, loop_thread = _start_background_loop("ws-ring-cap")

    class _SlightlySlowWS:
        async def send_text(self, payload: str) -> None:
            await asyncio.sleep(0.02)  # health: allow HX013 -- simulated slow socket send exceeding _WS_WRITE_TIMEOUT_S

    try:
        transport = ws_mod.WSTransport(_SlightlySlowWS(), loop, peer="127.0.0.1:9003")
        for idx in range(38):
            assert transport.write({"jsonrpc": "2.0", "id": f"req-{idx}", "result": {}}) is True

        assert _wait_until(lambda: transport.write_diagnostics()["drained_after_stall"] == 38, timeout=5.0)
        diag = transport.write_diagnostics()
        assert diag["slow_writes"] == 38
        assert diag["drained_after_stall"] == 38
        assert len(diag["recent_stalls"]) == 32
        assert [s["req_id"] for s in diag["recent_stalls"]] == [f"req-{i}" for i in range(6, 38)]
        # Defensive JSON-serializable check
        assert json.loads(json.dumps(diag))["slow_writes"] == 38
    finally:
        _stop_background_loop(loop, loop_thread)

    # Verify handle_ws `ws closed` disconnect summary carries slow_writes / drained_after_stall / failed_after_stall / dropped_best_effort
    caplog.clear()
    inbound = iter([json.dumps({"jsonrpc": "2.0", "id": "slow-1", "method": "probe.slow", "params": {}})])
    ev_slow_release: asyncio.Event | None = None
    ev_slow_drained: asyncio.Event | None = None

    def _probe_slow_handler(rid: object, _params: dict) -> dict:
        t = server.current_transport()
        assert t is not None
        t.write({"jsonrpc": "2.0", "method": "event", "params": {"type": "tool.start", "id": "ev-slow"}})
        assert ev_slow_release is not None
        t._loop.call_soon_threadsafe(ev_slow_release.set)
        return {"jsonrpc": "2.0", "id": rid, "result": {"ok": True}}

    monkeypatch.setitem(server._methods, "probe.slow", _probe_slow_handler)

    class _DisconnectWS:
        client = type("Client", (), {"host": "127.0.0.1", "port": 53849})()

        async def accept(self) -> None:
            nonlocal ev_slow_release, ev_slow_drained
            ev_slow_release = asyncio.Event()
            ev_slow_drained = asyncio.Event()

        async def send_text(self, line: str) -> None:
            if '"ev-slow"' in line:
                assert ev_slow_release is not None and ev_slow_drained is not None
                await asyncio.wait_for(ev_slow_release.wait(), timeout=2.0)
                ev_slow_drained.set()

        async def receive_text(self) -> str:
            try:
                return next(inbound)
            except StopIteration:
                assert ev_slow_drained is not None
                await asyncio.wait_for(ev_slow_drained.wait(), timeout=2.0)
                await async_wait_until(
                    lambda: any("ws write drained after stall" in r.getMessage() for r in caplog.records),
                    timeout=2.0,
                    what="post-stall drain callback before disconnect",
                )
                raise ws_mod._WebSocketDisconnect()

        async def close(self, **_kw: object) -> None:
            pass

    asyncio.run(ws_mod.handle_ws(_DisconnectWS()))
    closed_logs = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.INFO and rec.getMessage().startswith("ws closed peer=127.0.0.1:53849")
    ]
    assert len(closed_logs) == 1
    assert "slow_writes=1" in closed_logs[0], closed_logs[0]
    assert "drained_after_stall=1" in closed_logs[0], closed_logs[0]
    assert "failed_after_stall=0" in closed_logs[0], closed_logs[0]
    assert "dropped_best_effort=0" in closed_logs[0], closed_logs[0]


# ── Task 2.1: Atomic In-Flight Backpressure Caps, Once-Only Release & write_best_effort ──


def test_backpressure_batch_and_byte_caps_abort_1011_while_single_large_batch_admitted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario: Hard in-flight batch (256) or queued byte (4 MiB) overflow fails closed with 1011 abort,
    whereas a single large batch on an empty transport is admitted."""
    import json

    assert ws_mod._WS_MAX_IN_FLIGHT_BATCHES == 256
    assert ws_mod._WS_MAX_IN_FLIGHT_BYTES == 4 * 1024 * 1024
    caplog.set_level(logging.WARNING, logger="tui_gateway.ws")

    sent: list[dict] = []
    close_codes: list[int] = []

    class _RecordWS:
        async def send_text(self, payload: str) -> None:
            sent.append(json.loads(payload))

        async def close(self, code: int = 1000) -> None:
            close_codes.append(code)

    # 1. Single large batch (> _WS_MAX_IN_FLIGHT_BYTES) on empty transport is admitted
    monkeypatch.setattr(ws_mod, "_WS_MAX_IN_FLIGHT_BYTES", 512)
    loop1, thread1 = _start_background_loop("ws-single-large")
    try:
        t1 = ws_mod.WSTransport(_RecordWS(), loop1, peer="127.0.0.1:9101")
        ok = t1.write({"jsonrpc": "2.0", "id": "large-1", "result": {"blob": "x" * 1024}})
        assert ok is True
        assert t1.closed is False
        assert t1.write_diagnostics()["backpressure_aborts"] == 0
        assert close_codes == []
        assert len(sent) == 1
    finally:
        _stop_background_loop(loop1, thread1)

    # 2. Queued byte accumulation exceeding _WS_MAX_IN_FLIGHT_BYTES triggers fail-closed 1011 abort
    monkeypatch.setattr(ws_mod, "_WS_WRITE_TIMEOUT_S", 0.02)
    close_codes.clear()
    loop2, thread2 = _start_background_loop("ws-byte-cap")
    try:
        t2 = ws_mod.WSTransport(_RecordWS(), loop2, peer="127.0.0.1:9102")
        frozen = threading.Event()
        unfreeze = threading.Event()
        loop2.call_soon_threadsafe(lambda: (frozen.set(), unfreeze.wait(timeout=2.0)))
        assert frozen.wait(timeout=2.0)

        # First 350B batch admitted onto stalled loop
        assert t2.write({"jsonrpc": "2.0", "id": "b1", "result": {"data": "a" * 350}}) is True
        assert t2.closed is False

        # Second 350B batch pushes queued in_flight_bytes > 512 -> immediate abort(1011), False
        t0 = time.monotonic()
        assert t2.write({"jsonrpc": "2.0", "id": "b2", "result": {"data": "b" * 350}}) is False
        assert (time.monotonic() - t0) < 0.5
        assert t2.closed is True
        assert t2.write_diagnostics()["backpressure_aborts"] == 1
        assert any(
            rec.levelno == logging.WARNING and "ws write backpressure cap exceeded" in rec.getMessage()
            for rec in caplog.records
        )

        unfreeze.set()
        assert _wait_until(lambda: close_codes == [1011])
        assert _wait_until(lambda: t2.write_diagnostics()["in_flight_batches"] == 0)
        assert t2.write_diagnostics()["in_flight_bytes"] == 0
    finally:
        _stop_background_loop(loop2, thread2)

    # 3. Queued batch count reaching _WS_MAX_IN_FLIGHT_BATCHES triggers fail-closed 1011 abort
    monkeypatch.setattr(ws_mod, "_WS_MAX_IN_FLIGHT_BYTES", 4 * 1024 * 1024)
    monkeypatch.setattr(ws_mod, "_WS_MAX_IN_FLIGHT_BATCHES", 3)
    close_codes.clear()
    loop3, thread3 = _start_background_loop("ws-batch-cap")
    try:
        t3 = ws_mod.WSTransport(_RecordWS(), loop3, peer="127.0.0.1:9103")
        frozen3 = threading.Event()
        unfreeze3 = threading.Event()
        loop3.call_soon_threadsafe(lambda: (frozen3.set(), unfreeze3.wait(timeout=2.0)))
        assert frozen3.wait(timeout=2.0)

        for idx in range(3):
            assert t3.write({"jsonrpc": "2.0", "id": f"m-{idx}", "result": {}}) is True
        assert t3.write_diagnostics()["in_flight_batches"] == 3
        assert t3.write({"jsonrpc": "2.0", "id": "m-overflow", "result": {}}) is False
        assert t3.closed is True
        assert t3.write_diagnostics()["backpressure_aborts"] == 1

        unfreeze3.set()
        assert _wait_until(lambda: close_codes == [1011])
        assert _wait_until(lambda: t3.write_diagnostics()["in_flight_batches"] == 0)
        assert t3.write_diagnostics()["in_flight_bytes"] == 0
    finally:
        _stop_background_loop(loop3, thread3)


def test_release_once_only_on_pre_start_cancellation_and_closed_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario: Cancelled or rejected scheduled batch releases in-flight counters exactly once."""
    monkeypatch.setattr(ws_mod, "_WS_WRITE_TIMEOUT_S", 0.02)

    class _NoopWS:
        async def send_text(self, payload: str) -> None:
            pass

        async def close(self, code: int = 1000) -> None:
            pass

    # 1. Closed loop (safe_schedule_threadsafe returns None) -> counters stay 0
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    t_closed = ws_mod.WSTransport(_NoopWS(), closed_loop, peer="127.0.0.1:9201")
    assert t_closed.write({"jsonrpc": "2.0", "id": "x", "result": {}}) is False
    diag_closed = t_closed.write_diagnostics()
    assert diag_closed["in_flight_batches"] == 0
    assert diag_closed["in_flight_bytes"] == 0

    t_closed_be = ws_mod.WSTransport(_NoopWS(), closed_loop, peer="127.0.0.1:9202")
    assert t_closed_be.write_best_effort({"jsonrpc": "2.0", "method": "event", "params": {"type": "cron.changed"}}) is False
    diag_closed_be = t_closed_be.write_diagnostics()
    assert diag_closed_be["in_flight_batches"] == 0
    assert diag_closed_be["in_flight_bytes"] == 0

    # 2. Pre-start task cancellation before _safe_send_many enters its coroutine body
    loop, thread = _start_background_loop("ws-pre-cancel")
    try:
        transport = ws_mod.WSTransport(_NoopWS(), loop, peer="127.0.0.1:9203")
        frozen = threading.Event()
        unfreeze = threading.Event()
        loop.call_soon_threadsafe(lambda: (frozen.set(), unfreeze.wait(timeout=2.0)))
        assert frozen.wait(timeout=2.0)

        assert transport.write({"jsonrpc": "2.0", "id": "c1", "result": {}}) is True
        assert transport.write_best_effort(
            {"jsonrpc": "2.0", "method": "event", "params": {"type": "sessions.changed"}}
        ) is True
        assert transport.write_diagnostics()["in_flight_batches"] == 2

        # Queue an immediate callback on the loop BEFORE queued run_coroutine_threadsafe callbacks?
        # Even simpler: cancel all tasks on the loop the instant unfreeze sets, or cancel via future.cancel()!
        # Calling fut.cancel() while loop is STILL frozen cancels the scheduled task BEFORE its first step!
        for trace_check in transport._recent_stalls:
            assert trace_check.entered_loop_at is None

        # Cancel all pending tasks on the loop before they can step by scheduling a task-canceller
        # ahead of or during loop wake, AND test concurrent.futures.Future.cancel() directly:
        from agent import async_utils
        captured_futs: list = []
        orig_sched = async_utils.safe_schedule_threadsafe

        def _capture_sched(coro, lp, **kw):
            fut = orig_sched(coro, lp, **kw)
            if fut is not None:
                captured_futs.append(fut)
            return fut

        monkeypatch.setattr(async_utils, "safe_schedule_threadsafe", _capture_sched)
        assert transport.write_best_effort(
            {"jsonrpc": "2.0", "method": "event", "params": {"type": "cron.changed"}}
        ) is True
        assert len(captured_futs) == 1
        assert transport.write_diagnostics()["in_flight_batches"] == 3

        # Cancel future while loop is still frozen (pre-start cancellation!)
        captured_futs[0].cancel()
        unfreeze.set()

        assert _wait_until(lambda: transport.write_diagnostics()["in_flight_batches"] == 0)
        diag = transport.write_diagnostics()
        assert diag["in_flight_batches"] == 0
        assert diag["in_flight_bytes"] == 0
    finally:
        _stop_background_loop(loop, thread)


def test_best_effort_non_blocking_wire_order_and_soft_drop_bounds(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenarios:
    1. write_best_effort returns immediately on stalled loop without waiting _WS_WRITE_TIMEOUT_S (10.0s),
       preserving wire order behind buffered streaming tokens and emitting zero `ws write slow` warnings.
    2. Excess write_best_effort calls past 16 batches or 512 KiB drop softly (incrementing dropped_best_effort)
       without closing the transport for critical RPC replies."""
    import json

    assert ws_mod._WS_BEST_EFFORT_MAX_IN_FLIGHT_BATCHES == 16
    assert ws_mod._WS_BEST_EFFORT_MAX_IN_FLIGHT_BYTES == 512 * 1024
    caplog.set_level(logging.WARNING, logger="tui_gateway.ws")

    sent: list[dict] = []

    class _CollectWS:
        async def send_text(self, payload: str) -> None:
            sent.append(json.loads(payload))

    loop, thread = _start_background_loop("ws-best-effort")
    try:
        transport = ws_mod.WSTransport(_CollectWS(), loop, peer="127.0.0.1:9301")

        # Buffer a streaming token first, then freeze the loop before the 33ms coalesce timer fires
        frozen = threading.Event()
        unfreeze = threading.Event()
        loop.call_soon_threadsafe(lambda: (frozen.set(), unfreeze.wait(timeout=3.0)))
        assert frozen.wait(timeout=2.0)

        assert transport.write(
            {"jsonrpc": "2.0", "method": "event", "params": {"type": "message.delta", "payload": {"text": "tok1"}}}
        ) is True

        # Keep default _WS_WRITE_TIMEOUT_S = 10.0s! 20 write_best_effort calls MUST finish in < 0.3s total!
        start_t = time.monotonic()
        for idx in range(20):
            ok = transport.write_best_effort(
                {"jsonrpc": "2.0", "method": "event", "params": {"type": "sessions.changed", "seq_hint": idx}}
            )
            assert ok is True
        elapsed = time.monotonic() - start_t
        assert elapsed < 0.3, f"write_best_effort blocked for {elapsed:.2f}s!"
        assert transport.closed is False

        mid = transport.write_diagnostics()
        assert mid["in_flight_batches"] == 16
        assert mid["dropped_best_effort"] == 4
        assert mid["slow_writes"] == 0
        assert "ws write slow" not in caplog.text

        # Byte-cap soft drop check on a separate stalled transport
        monkeypatch.setattr(ws_mod, "_WS_BEST_EFFORT_MAX_IN_FLIGHT_BYTES", 300)
        assert transport.write_best_effort(
            {"jsonrpc": "2.0", "method": "event", "params": {"type": "skin.changed", "blob": "z" * 400}}
        ) is True
        assert transport.write_diagnostics()["dropped_best_effort"] == 5
        assert transport.closed is False

        # Unfreeze loop: buffered message.delta MUST arrive BEFORE first sessions.changed, and critical write() works!
        unfreeze.set()
        assert _wait_until(lambda: transport.write_diagnostics()["in_flight_batches"] == 0)
        assert sent[0]["params"]["type"] == "message.delta"
        assert sent[1]["params"]["type"] == "sessions.changed"
        assert len(sent) == 1 + 16  # 1 buffered token + 16 admitted best-effort frames

        # Critical synchronous write() still succeeds on the open transport
        assert transport.write({"jsonrpc": "2.0", "id": "crit-1", "result": {"ok": True}}) is True
        assert sent[-1]["id"] == "crit-1"
        assert transport.closed is False
    finally:
        _stop_background_loop(loop, thread)


# ── Task 2.2: Non-Blocking Global Change Broadcasts & Legacy Fallback ────────


def test_global_broadcast_and_skin_change_watcher_use_best_effort_with_write_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path,
) -> None:
    """Scenarios:
    1. server._broadcast_global_event does not block hermes-change-watcher during a stalled WS loop,
       emits zero `ws write slow` warnings, soft-drops excess past 16, and falls back to .write() on
       non-WS transports (StdioTransport / recording doubles).
    2. change_watcher._broadcast_skin_if_changed secondary-home fanout also uses write_best_effort
       with .write() fallback."""
    import json
    from tui_gateway import server

    caplog.set_level(logging.WARNING, logger="tui_gateway.ws")

    class _LegacyWriteOnlyTransport:
        def __init__(self, *, skin_home: str | None = None) -> None:
            self.frames: list[dict] = []
            self.skin_home = skin_home

        def write(self, obj: dict) -> bool:
            self.frames.append(obj)
            return True

        def close(self) -> None:
            pass

    sent_ws1: list[dict] = []
    sent_ws2: list[dict] = []

    class _CollectWS:
        def __init__(self, sink: list[dict]) -> None:
            self._sink = sink

        async def send_text(self, payload: str) -> None:
            self._sink.append(json.loads(payload))

    loop1, thread1 = _start_background_loop("ws-bcast-1")
    loop2, thread2 = _start_background_loop("ws-bcast-2")
    saved_live = set(server._live_transports)
    server._live_transports.clear()
    try:
        ws_peer1 = ws_mod.WSTransport(_CollectWS(sent_ws1), loop1, peer="127.0.0.1:9401")
        ws_peer2 = ws_mod.WSTransport(_CollectWS(sent_ws2), loop2, peer="127.0.0.1:9402")
        legacy_peer = _LegacyWriteOnlyTransport()

        # Freeze both WS event loops
        f1, u1 = threading.Event(), threading.Event()
        f2, u2 = threading.Event(), threading.Event()
        loop1.call_soon_threadsafe(lambda: (f1.set(), u1.wait(timeout=3.0)))
        loop2.call_soon_threadsafe(lambda: (f2.set(), u2.wait(timeout=3.0)))
        assert f1.wait(timeout=2.0) and f2.wait(timeout=2.0)

        server.register_live_transport(ws_peer1)
        server.register_live_transport(ws_peer2)
        server.register_live_transport(legacy_peer)

        # Probe 1: with _WS_WRITE_TIMEOUT_S=0.2, synchronous write() across 2 stalled peers would take >=0.4s
        # and log `ws write slow`; non-blocking broadcast must return immediately with slow_writes == 0.
        monkeypatch.setattr(ws_mod, "_WS_WRITE_TIMEOUT_S", 0.2)
        t0 = time.monotonic()
        server._broadcast_global_event("sessions.changed", {})
        elapsed_first = time.monotonic() - t0
        assert elapsed_first < 0.15, f"_broadcast_global_event blocked for {elapsed_first:.2f}s"
        assert ws_peer1.write_diagnostics()["slow_writes"] == 0
        assert ws_peer2.write_diagnostics()["slow_writes"] == 0
        assert "ws write slow" not in caplog.text
        assert len(legacy_peer.frames) == 1
        assert legacy_peer.frames[0]["params"]["type"] == "sessions.changed"

        # Probe 2: restore real 10.0s timeout and burst 19 more global broadcasts (20 total -> 16 queued, 4 dropped)
        monkeypatch.setattr(ws_mod, "_WS_WRITE_TIMEOUT_S", 10.0)
        t_burst = time.monotonic()
        for _ in range(19):
            server._broadcast_global_event("cron.changed", {})
        assert (time.monotonic() - t_burst) < 0.3
        assert ws_peer1.write_diagnostics()["in_flight_batches"] == 16
        assert ws_peer1.write_diagnostics()["dropped_best_effort"] == 4
        assert ws_peer1.closed is False
        assert len(legacy_peer.frames) == 20

        # Probe 3: secondary-home _broadcast_skin_if_changed uses write_best_effort + .write() fallback
        sec_home = str(tmp_path / "sec_home")
        ws_skin_peer = ws_mod.WSTransport(_CollectWS(sent_ws1), loop1, peer="127.0.0.1:9403")
        ws_skin_peer.skin_home = sec_home
        legacy_skin_peer = _LegacyWriteOnlyTransport(skin_home=sec_home)
        server.register_live_transport(ws_skin_peer)
        server.register_live_transport(legacy_skin_peer)

        monkeypatch.setattr(ws_mod, "_WS_WRITE_TIMEOUT_S", 0.2)
        monkeypatch.setattr(server, "_skin_sig_by_home", {sec_home: ("old", 1.0)}, raising=False)
        monkeypatch.setattr(server, "_last_skin_sig", ("main", 1.0), raising=False)
        monkeypatch.setattr(server, "_skin_sig", lambda: ("main", 1.0))
        monkeypatch.setattr(server, "_under_home", lambda _h, fn: ("new", 2.0) if fn is server._skin_sig else {"name": "nord", "colors": {}})

        t_skin = time.monotonic()
        server._broadcast_skin_if_changed()
        assert (time.monotonic() - t_skin) < 0.15
        assert ws_skin_peer.write_diagnostics()["slow_writes"] == 0
        assert ws_skin_peer.write_diagnostics()["in_flight_batches"] == 1
        assert len(legacy_skin_peer.frames) == 1
        assert legacy_skin_peer.frames[0]["params"]["type"] == "skin.changed"

        # Unfreeze loops and verify clean drain
        u1.set()
        u2.set()
        assert _wait_until(lambda: ws_peer1.write_diagnostics()["in_flight_batches"] == 0)
        assert _wait_until(lambda: ws_peer2.write_diagnostics()["in_flight_batches"] == 0)
        assert _wait_until(lambda: ws_skin_peer.write_diagnostics()["in_flight_batches"] == 0)
        assert len(sent_ws1) == 16 + 1
        assert len(sent_ws2) == 16
    finally:
        u1.set()
        u2.set()
        server._live_transports.clear()
        server._live_transports.update(saved_live)
        _stop_background_loop(loop1, thread1)
        _stop_background_loop(loop2, thread2)


# ── Issue #3: Mid-Stall Event-Loop Stack Attribution & Sampler Lifecycle ──────


def test_loop_lag_stall_warning_includes_mid_stall_loop_stack(caplog: pytest.LogCaptureFixture) -> None:
    """Scenario: A real blocked event loop (`time.sleep` inside a named helper on the loop thread)
    emits `event loop stalled ... (GIL pressure suspected) | loop_stack=...` naming the helper
    function and file:line, while keeping `get_loop_lag_snapshot()` keys backward-compatible."""
    loop, thread = _start_background_loop("test-lag-stack-attr")
    log = logging.getLogger("test.loop_lag_stack")
    caplog.set_level(logging.WARNING, logger="test.loop_lag_stack")
    expected_keys = {"monitored", "loop_tick_age_s", "last_lag_s", "max_lag_s", "stall_count"}
    sleep_lineno: list[int] = []
    stop_handle = None
    try:
        async def _install() -> object:
            return ws_mod.install_loop_lag_monitor(
                loop, logger=log, interval_s=0.03, stall_threshold_s=0.08,
            )

        stop_handle = asyncio.run_coroutine_threadsafe(_install(), loop).result(timeout=2.0)
        assert set(ws_mod.get_loop_lag_snapshot(loop).keys()) == expected_keys

        def _blocking_sync_stall_helper() -> None:
            frame = inspect.currentframe()
            assert frame is not None
            sleep_lineno.append(frame.f_lineno + 1)
            time.sleep(0.20)  # health: allow HX013 -- real blocking sleep on the event loop IS the stall under test

        loop.call_soon_threadsafe(_blocking_sync_stall_helper)
        wait_until(
            lambda: ws_mod.get_loop_lag_snapshot(loop)["stall_count"] >= 1,
            timeout=2.0,
            what="overdue call_later stall tick to fire with sampled stack",
        )

        after_snap = ws_mod.get_loop_lag_snapshot(loop)
        assert set(after_snap.keys()) == expected_keys
        assert after_snap["stall_count"] == 1

        stall_warnings = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelno == logging.WARNING and "event loop stalled" in rec.getMessage()
        ]
        assert len(stall_warnings) == 1, f"Expected 1 stall warning, got {stall_warnings!r}"
        msg = stall_warnings[0]
        assert re.search(
            r"^event loop stalled \d+\.\ds \(GIL pressure suspected\) \| loop_stack=",
            msg,
        ), f"Expected loop_stack suffix on stall warning, got: {msg!r}"
        assert sleep_lineno, "Helper should have recorded sleep line number"
        expected_frame = f"test_ws_write_stall_observability.py:{sleep_lineno[0]}:_blocking_sync_stall_helper"
        assert expected_frame in msg, f"Expected {expected_frame!r} in warning: {msg!r}"
    finally:
        if callable(stop_handle):
            stop_handle()
        _stop_background_loop(loop, thread)


def test_loop_lag_stop_terminates_sampler_thread_cleanly() -> None:
    """Scenario: `stop()` signals the daemon sampler thread and exits cleanly without hanging."""
    loop, thread = _start_background_loop("test-lag-stop-sampler")
    try:
        async def _install() -> object:
            return ws_mod.install_loop_lag_monitor(loop, interval_s=0.05, stall_threshold_s=5.0)

        stop_handle = asyncio.run_coroutine_threadsafe(_install(), loop).result(timeout=2.0)
        mon = ws_mod._loop_lag_monitors.get(loop)
        assert mon is not None
        sampler = mon.sampler_thread
        assert sampler is not None and sampler.is_alive()
        assert sampler.daemon is True

        stop_handle()
        sampler.join(timeout=0.5)
        assert not sampler.is_alive(), "Sampler thread remained alive after stop()"
    finally:
        _stop_background_loop(loop, thread)


def test_loop_lag_ephemeral_unstopped_closed_loop_exits_sampler_and_gcs() -> None:
    """Scenario: An ephemeral monitored loop closed without calling `stop()` neither leaks a strong
    loop reference nor leaves the sampler thread running."""
    def _create_and_close_unstopped() -> tuple[
        weakref.ReferenceType[asyncio.AbstractEventLoop],
        threading.Thread,
    ]:
        ephemeral = asyncio.new_event_loop()

        async def _arm_on_loop() -> threading.Thread:
            ws_mod.install_loop_lag_monitor(ephemeral, interval_s=5.0, stall_threshold_s=10.0)
            mon = ws_mod._loop_lag_monitors.get(ephemeral)
            assert mon is not None
            assert mon.sampler_thread is not None and mon.sampler_thread.is_alive()
            return mon.sampler_thread

        sampler = ephemeral.run_until_complete(_arm_on_loop())
        ephemeral.close()
        return weakref.ref(ephemeral), sampler

    loop_ref, sampler_thread = _create_and_close_unstopped()
    gc.collect()
    assert loop_ref() is None, "Sampler or monitor kept a strong reference to closed ephemeral loop"
    wait_until(
        lambda: not sampler_thread.is_alive(),
        timeout=1.5,
        what="sampler thread to exit automatically after unstopped loop close/GC",
    )


def test_capture_thread_stack_24_frames_and_splices_hermes_caller_above_deep_transport_frames(
    tmp_path: Path,
) -> None:
    """Task 8.1: _LOOP_STACK_MAX_FRAMES == 24 and _capture_thread_stack surfaces enclosing Hermes caller frames above deep third-party transport stacks without leaking FrameType/EventLoop refs."""
    assert ws_mod._LOOP_STACK_MAX_FRAMES == 24

    fake_third_party_file = str(tmp_path / "site_packages" / "httpcore" / "_sync" / "connection.py")
    fake_socket_file = str(tmp_path / "stdlib" / "socket.py")
    fake_bootstrap_file = str((WORKTREE_ROOT / "hermes_bootstrap.py").resolve())

    ns: dict[str, object] = {}
    exec(
        compile(
            "def fake_getaddrinfo(ready_ev, release_ev):\n"
            "    ready_ev.set()\n"
            "    release_ev.wait(timeout=3.0)\n",
            fake_socket_file,
            "exec",
        ),
        ns,
    )
    exec(
        compile(
            "def _happy_eyeballs_create_connection(fn, ready_ev, release_ev):\n"
            "    return fn(ready_ev, release_ev)\n",
            fake_bootstrap_file,
            "exec",
        ),
        ns,
    )
    exec(
        compile(
            "def transport_depth(depth, boot_fn, sock_fn, ready_ev, release_ev):\n"
            "    if depth <= 0:\n"
            "        return boot_fn(sock_fn, ready_ev, release_ev)\n"
            "    return transport_depth(depth - 1, boot_fn, sock_fn, ready_ev, release_ev)\n",
            fake_third_party_file,
            "exec",
        ),
        ns,
    )
    transport_depth = ns["transport_depth"]
    boot_fn = ns["_happy_eyeballs_create_connection"]
    sock_fn = ns["fake_getaddrinfo"]

    ready_ev = threading.Event()
    release_ev = threading.Event()
    sampled_default: list[str | None] = []
    sampled_narrow: list[str | None] = []
    loop_ref_holder: list[weakref.ReferenceType[asyncio.AbstractEventLoop]] = []

    def _hermes_repo_caller_above_httpx() -> None:
        local_loop = asyncio.new_event_loop()
        loop_ref_holder.append(weakref.ref(local_loop))
        try:
            # 12 third-party frames + hermes_bootstrap + socket.getaddrinfo = 14 frames below this caller.
            transport_depth(11, boot_fn, sock_fn, ready_ev, release_ev)  # type: ignore[operator]
        finally:
            local_loop.close()
            del local_loop

    worker = threading.Thread(target=_hermes_repo_caller_above_httpx, name="test-deep-stack", daemon=True)
    worker.start()
    try:
        assert ready_ev.wait(timeout=2.0)
        assert worker.ident is not None
        sampled_default.append(ws_mod._capture_thread_stack(worker.ident))
        # Also verify >max_frames fallback when max_frames=8 (innermost 8 frames are only socket + hermes_bootstrap + 6 httpcore frames).
        sampled_narrow.append(ws_mod._capture_thread_stack(worker.ident, max_frames=8))
    finally:
        release_ev.set()
        worker.join(timeout=2.0)

    stack_24 = sampled_default[0] or ""
    assert "_hermes_repo_caller_above_httpx" in stack_24, f"Missing Hermes caller in 24-frame stack: {stack_24}"
    assert "hermes_bootstrap.py:" in stack_24 and "fake_getaddrinfo" in stack_24, stack_24

    stack_8 = sampled_narrow[0] or ""
    assert "_hermes_repo_caller_above_httpx" in stack_8, f"App-frame-aware splice missing in narrow stack: {stack_8}"
    assert "fake_getaddrinfo" in stack_8, stack_8

    del sampled_default, sampled_narrow
    gc.collect()
    assert loop_ref_holder and loop_ref_holder[0]() is None, "_capture_thread_stack leaked strong frame/loop ref"
