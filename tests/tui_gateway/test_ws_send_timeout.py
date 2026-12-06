"""A stalled ``send_text`` must have a bounded lifetime (#106369).

``_safe_send_many`` awaits the socket while holding the connection-wide ``_send_lock``. Without a
deadline, one send parked by socket backpressure trapped every later event and RPC reply behind the
lock on an apparently open connection, so reconnect recovery never started.
"""

from __future__ import annotations

import asyncio
import json
import logging

from tui_gateway import server
from tui_gateway import ws as ws_mod
from tui_gateway.ws import WSTransport


class _StalledWS:
    """``send_text`` never completes (kernel backpressure); ``close`` is observable."""

    def __init__(self) -> None:
        self.closed_with: list[int] = []
        self._release = asyncio.Event()

    async def send_text(self, line: str) -> None:
        await self._release.wait()

    async def close(self, code: int = 1000) -> None:
        self.closed_with.append(code)
        self._release.set()


class _FastWS:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, line: str) -> None:
        self.sent.append(line)


def test_stalled_send_closes_socket_and_releases_queued_reply(monkeypatch):
    # raising=False: on a base without the deadline the test must fail on the SYMPTOM (sends never terminate).
    monkeypatch.setattr("tui_gateway.ws._WS_SEND_DEADLINE_S", 0.05, raising=False)

    async def _run() -> None:
        ws = _StalledWS()
        transport = WSTransport(ws, asyncio.get_running_loop(), peer="127.0.0.1:1")
        progress = asyncio.create_task(transport.write_async({"method": "event", "params": {"type": "tool.progress"}}))
        await asyncio.sleep(0)  # progress is now inside send_text, holding _send_lock
        reply = asyncio.create_task(transport.write_async({"id": "submit", "result": {"status": "streaming"}}))
        # The loop stays responsive; both sends must still terminate within the deadline (not the 2s cap).
        results = await asyncio.wait_for(asyncio.gather(progress, reply), timeout=2.0)
        assert results == [False, False], "a send that missed the deadline must report failure, not success"
        assert transport.closed, "the transport must latch closed so handle_ws teardown/reconnect can run"
        await asyncio.sleep(0)  # let the scheduled close task run
        assert ws.closed_with == [1011], "the stalled socket must be closed, not left half-open"

    asyncio.run(_run())


def test_progress_then_final_ordering_preserved_on_healthy_socket():
    async def _run() -> None:
        ws = _FastWS()
        transport = WSTransport(ws, asyncio.get_running_loop(), peer="127.0.0.1:1")
        assert await transport.write_async({"method": "event", "params": {"type": "tool.progress"}})
        assert await transport.write_async({"method": "event", "params": {"type": "message.complete"}})
        assert await transport.write_async({"id": "submit", "result": {"status": "done"}})
        assert not transport.closed
        assert [json.loads(s).get("params", {}).get("type", "reply") for s in ws.sent] == [
            "tool.progress", "message.complete", "reply",
        ]

    asyncio.run(_run())


def _stub_handle_ws_globals(monkeypatch) -> None:
    monkeypatch.setattr(ws_mod, "_start_backend_liveness", lambda: None)
    monkeypatch.setattr(server, "_ensure_skin_watcher", lambda: None)
    monkeypatch.setattr(server, "_ensure_lease_watcher", lambda: None)
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0)


def test_ready_frame_send_failure_logs_warning_not_error(monkeypatch, caplog):
    """ISS-07(b): peer disconnect before gateway.ready already logged ws send failed at WARNING;
    handle_ws must log ready-frame failure at WARNING rather than ERROR."""
    _stub_handle_ws_globals(monkeypatch)
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")

    class _DisconnectedBeforeReadyWS:
        client = type("Client", (), {"host": "127.0.0.1", "port": 51001})()

        async def accept(self) -> None:
            pass

        async def send_text(self, line: str) -> None:
            raise ws_mod._WebSocketDisconnect(1006)

        async def receive_text(self) -> str:
            raise AssertionError("receive_text must not run after ready frame send failed")

        async def close(self, **_kw: object) -> None:
            pass

    asyncio.run(ws_mod.handle_ws(_DisconnectedBeforeReadyWS()))

    ready_warns = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "ws ready frame send failed peer=127.0.0.1:51001" in r.getMessage()
    ]
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(ready_warns) == 1
    assert errors == []


def test_receive_loop_treats_disconnected_state_errors_as_clean_disconnect(monkeypatch, caplog):
    """ISS-07(a): Starlette's WebSocketDisconnected and RuntimeError('WebSocket is not connected...')
    on receive_text (e.g. after server-initiated close) exit cleanly without logging ws receive failed,
    while unrelated RuntimeErrors still log ERROR."""
    from starlette.websockets import WebSocketDisconnected

    _stub_handle_ws_globals(monkeypatch)
    caplog.set_level(logging.INFO, logger="tui_gateway.ws")

    def _make_ws(exc_to_raise: Exception):
        class _DropOnReceiveWS:
            client = type("Client", (), {"host": "127.0.0.1", "port": 51002})()

            async def accept(self) -> None:
                pass

            async def send_text(self, line: str) -> None:
                pass

            async def receive_text(self) -> str:
                raise exc_to_raise

            async def close(self, **_kw: object) -> None:
                pass

        return _DropOnReceiveWS()

    for disconnect_exc in (
        WebSocketDisconnected('WebSocket is not connected. Need to call "accept" first.'),
        RuntimeError('WebSocket is not connected. Need to call "accept" first.'),
        RuntimeError('Cannot call "receive" once a disconnect message has been received.'),
    ):
        caplog.clear()
        asyncio.run(ws_mod.handle_ws(_make_ws(disconnect_exc)))
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [], f"Unexpected ERROR log for {disconnect_exc!r}: {[r.getMessage() for r in errors]}"
        closed_logs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ws closed ")]
        assert len(closed_logs) == 1 and "reason=client_disconnect" in closed_logs[0]

    # Guard against swallowing genuine application RuntimeErrors in the receive loop.
    caplog.clear()
    asyncio.run(ws_mod.handle_ws(_make_ws(RuntimeError("unexpected internal bug"))))
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR and "ws receive failed" in r.getMessage()]
    assert len(errors) == 1
