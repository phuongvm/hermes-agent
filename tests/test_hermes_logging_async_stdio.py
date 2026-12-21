"""Regression tests for non-blocking queued console and detached _RedactingStdio log emission (Task 8.3)."""

from __future__ import annotations

import asyncio
import io
import logging
import sys
import threading
import time
from pathlib import Path

import pytest

import hermes_logging as hl


class _SlowUnderlyingStream:
    """Simulated detached stdio file handle whose write() blocks for 0.5s."""

    encoding = "utf-8"

    def __init__(self, delay_s: float = 0.5) -> None:
        self._buf = io.StringIO()
        self._lock = threading.Lock()
        self._delay_s = delay_s
        self.closed = False
        self.write_threads: list[int] = []

    def write(self, text: str) -> int:
        if self._delay_s > 0:
            time.sleep(self._delay_s)  # health: allow HX013 -- 0.5s blocking stdio write IS the stall behavior under test
        with self._lock:
            self.write_threads.append(threading.get_ident())
            return self._buf.write(text)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def getvalue(self) -> str:
        with self._lock:
            return self._buf.getvalue()


def test_slow_redacting_stdio_write_does_not_block_event_loop_and_reset_keeps_stdio_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario: setup_logging(mode='gateway') + redact_detached_stdio() routes console StreamHandler through QueueListener so 0.5s write() returns < 50ms on event loop, redacts secrets, and _reset_queued_handlers() never closes stdio."""
    from agent.redact import RedactingFormatter

    assert hasattr(hl, "offload_stdio_handlers_to_queue"), "offload_stdio_handlers_to_queue missing"

    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    hl._reset_queued_handlers()

    slow_out = _SlowUnderlyingStream(delay_s=0.0)
    slow_err = _SlowUnderlyingStream(delay_s=0.5)
    monkeypatch.setattr(sys, "stdout", slow_out)
    monkeypatch.setattr(sys, "stderr", slow_err)

    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(RedactingFormatter("%(levelname)s %(name)s: %(message)s"))

    try:
        root.handlers = [console_handler]
        hl.setup_logging(hermes_home=tmp_path / "hermes_home", mode="gateway", force=True)
        hl.redact_detached_stdio()
        # Console handler must be offloaded off root onto QueueListener.
        assert console_handler not in root.handlers
        assert getattr(console_handler, "_hermes_queued_stdio", False) is True

        secret_token = "sk-ant-api03-secretvalue1234567890abcdefghijklmnop"
        loop_tid: list[int] = []

        async def _emit_on_loop() -> float:
            loop_tid.append(threading.get_ident())
            t0 = time.perf_counter()
            logging.getLogger("hermes_cli.web_server").warning(
                "[API_ROUTE_SLOW] path=/api/status token=%s", secret_token
            )
            return (time.perf_counter() - t0) * 1000.0

        elapsed_ms = asyncio.run(_emit_on_loop())
        assert elapsed_ms < 50.0, f"Event-loop warning blocked for {elapsed_ms:.2f}ms on slow _RedactingStdio!"

        hl.flush_log_queue()
        written = slow_err.getvalue()
        assert "[API_ROUTE_SLOW]" in written
        assert secret_token not in written
        assert slow_err.write_threads and all(tid != loop_tid[0] for tid in slow_err.write_threads)

        hl._reset_queued_handlers()
        assert slow_err.closed is False
        assert slow_out.closed is False
        assert sys.__stderr__ is None or sys.__stderr__.closed is False
        assert sys.__stdout__ is None or sys.__stdout__.closed is False
    finally:
        hl._reset_queued_handlers()
        root.handlers = saved_handlers
        root.setLevel(saved_level)
