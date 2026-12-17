"""W0.3: Stream-kill reason tags, effective threshold logging, and LAN prefill cutover guard."""

from __future__ import annotations

import logging
import threading
from types import SimpleNamespace
from unittest import mock

import pytest

from agent.chat_completion_helpers import _StreamingCall
from tools import sliced_delegation as sd


class _HarnessMonitor(_StreamingCall):
    """Combines monitor loop with real ``_kill_stale_stream`` log formatting for seam testing."""

    def __init__(self, *, base_url: str, provider: str = "custom", stale_timeout: float = 900.0, chunks: int | None = 0):
        self.agent = SimpleNamespace(
            base_url=base_url,
            provider=provider,
            model="cb-agent-coder",
            _interrupt_requested=False,
            _emit_wait_notice=lambda *a, **kw: None,
            _emit_diagnostic_wait=lambda *a, **kw: None,
            _touch_activity=lambda *a, **kw: None,
            _buffer_diagnostic_status=lambda *a, **kw: None,
            _consecutive_stream_stale_kills=0,
        )
        self.api_kwargs = {"model": "cb-agent-coder", "messages": [{"role": "user", "content": "hi"}]}
        self._stream_stale_timeout = stale_timeout
        self._call_done = threading.Event()
        self.last_chunk_time = {"t": 0.0}
        self.deltas_were_sent = {"yes": False}
        self.first_delta_fired = {"done": False}
        self.clients = SimpleNamespace(
            diag=({"chunks": chunks} if chunks is not None else None),
            close_once=lambda *_a, **_kw: None,
        )
        self.stream_attempt_lock = threading.Lock()
        self.stream_attempt_state = {"current": 1, "cancelled": set()}
        self._stale_counted_attempts: set[int] = set()
        self._attempt_stream_response = None
        self.worker = None
        self.kills: list[dict] = []

    def _poll_local_load_notice(self, now: float) -> bool:
        return False

    def _heartbeat(self, idle_s: int) -> None:
        return None

    def _cancel_current_stream_attempt(self, reason: str) -> None:
        return None

    def _shutdown_stale_attempt_socket(self, response) -> None:
        return None

    def _rearm_or_abandon_after_kill(self, elapsed: float) -> None:
        self.kills.append({"elapsed": elapsed})
        self._call_done.set()


def test_resolve_silent_stream_cutover_scales_for_local_900s_ceiling(monkeypatch):
    monkeypatch.delenv("HERMES_SILENT_STREAM_CUTOVER_S", raising=False)
    assert sd.resolve_silent_stream_cutover_s(waits_like_local=False, stream_stale_timeout=900.0) == 180.0
    assert sd.resolve_silent_stream_cutover_s(waits_like_local=True, stream_stale_timeout=900.0) == 900.0
    assert sd.resolve_silent_stream_cutover_s(waits_like_local=True, stream_stale_timeout=1200.0) == 1200.0
    # Explicit operator override below 900s is still honoured on local endpoints.
    assert (
        sd.resolve_silent_stream_cutover_s(
            waits_like_local=True, stream_stale_timeout=900.0, explicit_cutover_s=240.0
        )
        == 240.0
    )
    monkeypatch.setenv("HERMES_SILENT_STREAM_CUTOVER_S", "210")
    assert sd.resolve_silent_stream_cutover_s(waits_like_local=True, stream_stale_timeout=900.0) == 210.0


def test_cloud_silent_cutover_logs_effective_180s_threshold_and_reason(monkeypatch, caplog):
    monkeypatch.delenv("HERMES_SILENT_STREAM_CUTOVER_S", raising=False)
    caplog.set_level(logging.WARNING, logger="agent.chat_completion_helpers")
    mon = _HarnessMonitor(base_url="https://api.example.com/v1", stale_timeout=900.0, chunks=0)

    clock = {"t": 0.0}

    def fake_time() -> float:
        return clock["t"]

    mon._call_done.wait = lambda timeout=None: clock.update(t=181.0)
    with mock.patch("agent.chat_completion_stream_monitor.time.time", side_effect=fake_time):
        mon._poll_until_done()

    assert len(mon.kills) == 1
    msgs = [r.getMessage() for r in caplog.records if "Stream stale for" in r.getMessage()]
    assert len(msgs) == 1
    assert "threshold 180s" in msgs[0]
    assert "reason=silent_cutover" in msgs[0]
    assert "chunks=0" in msgs[0]


def test_lan_endpoint_prefill_not_killed_at_180s_until_900s_ceiling(monkeypatch, caplog):
    monkeypatch.delenv("HERMES_SILENT_STREAM_CUTOVER_S", raising=False)
    caplog.set_level(logging.WARNING, logger="agent.chat_completion_helpers")
    mon = _HarnessMonitor(base_url="http://192.168.100.110:20128/v1", stale_timeout=900.0, chunks=0)

    ticks = iter([181.0, 450.0, 901.0])
    clock = {"t": 0.0}

    def step_wait(timeout=None):
        try:
            clock["t"] = next(ticks)
        except StopIteration:
            mon._call_done.set()

    mon._call_done.wait = step_wait
    with mock.patch("agent.chat_completion_stream_monitor.time.time", side_effect=lambda: clock["t"]):
        mon._poll_until_done()

    # Must NOT have killed at 181s or 450s; kills only once past 900s.
    assert len(mon.kills) == 1
    assert mon.kills[0]["elapsed"] >= 900.0
    msgs = [r.getMessage() for r in caplog.records if "Stream stale for" in r.getMessage()]
    assert len(msgs) == 1
    assert "threshold 900s" in msgs[0]
    assert "reason=stale_threshold" in msgs[0]
    assert "chunks=0" in msgs[0]


def test_post_chunk_stall_logs_stale_threshold_and_chunk_count(monkeypatch, caplog):
    monkeypatch.delenv("HERMES_SILENT_STREAM_CUTOVER_S", raising=False)
    caplog.set_level(logging.WARNING, logger="agent.chat_completion_helpers")
    mon = _HarnessMonitor(base_url="https://api.example.com/v1", stale_timeout=300.0, chunks=7)

    ticks = iter([181.0, 305.0])
    clock = {"t": 0.0}

    def step_wait(timeout=None):
        clock["t"] = next(ticks)

    mon._call_done.wait = step_wait
    with mock.patch("agent.chat_completion_stream_monitor.time.time", side_effect=lambda: clock["t"]):
        mon._poll_until_done()

    assert len(mon.kills) == 1
    assert mon.kills[0]["elapsed"] >= 300.0
    msgs = [r.getMessage() for r in caplog.records if "Stream stale for" in r.getMessage()]
    assert len(msgs) == 1
    assert "threshold 300s" in msgs[0]
    assert "reason=stale_threshold" in msgs[0]
    assert "chunks=7" in msgs[0]


def test_missing_clients_diag_with_delivered_deltas_does_not_trigger_180s_silent_cutover(
    monkeypatch, caplog
):
    monkeypatch.delenv("HERMES_SILENT_STREAM_CUTOVER_S", raising=False)
    caplog.set_level(logging.WARNING, logger="agent.chat_completion_helpers")
    mon = _HarnessMonitor(base_url="https://api.example.com/v1", stale_timeout=300.0, chunks=None)
    mon.deltas_were_sent["yes"] = True

    ticks = iter([181.0, 305.0])
    clock = {"t": 0.0}
    mon._call_done.wait = lambda timeout=None: clock.update(t=next(ticks))
    with mock.patch("agent.chat_completion_stream_monitor.time.time", side_effect=lambda: clock["t"]):
        mon._poll_until_done()

    assert len(mon.kills) == 1
    assert mon.kills[0]["elapsed"] >= 300.0
    msgs = [r.getMessage() for r in caplog.records if "Stream stale for" in r.getMessage()]
    assert "reason=stale_threshold" in msgs[0]
