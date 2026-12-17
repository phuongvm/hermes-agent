"""Tests for the Buzz WebSocket transport (NIP-42) and Nostr signing module.

The signing module and WS transport were contributed in PR #73636 by
@ScaleLeanChris and consolidated onto the merged poll-based adapter; these
tests cover the crypto (against the official BIP-340 vector) and the WS
lifecycle as wired into BuzzAdapter.
"""

import asyncio
import json
import time

import pytest

from tests.gateway._plugin_adapter_loader import load_plugin_adapter

_buzz_mod = load_plugin_adapter("buzz")
BuzzAdapter = _buzz_mod.BuzzAdapter

import importlib.util as _ilu
from pathlib import Path as _Path

_auth_path = _Path(_buzz_mod.__file__).with_name("nostr_auth.py")
_spec = _ilu.spec_from_file_location("plugin_adapter_buzz_nostr_auth", _auth_path)
nostr_auth = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(nostr_auth)

SELF_PUBKEY = "9fd5c7ba6d3ef224da78f541e0fcb9c50f72cc63edb19aae76ac6a0474dfa860"
# BIP-340 test vector 0 private key
TEST_PRIVATE_KEY = "00" * 31 + "03"
CHANNEL = "ccc2bc1a-7a82-5a8f-8c4e-57a070cbe7cd"


def _make_adapter(extra=None):
    from gateway.config import PlatformConfig

    cfg = PlatformConfig(enabled=True, extra={"relay_url": "https://test.relay", **(extra or {})})
    adapter = BuzzAdapter(cfg)
    adapter._self_pubkey = SELF_PUBKEY
    adapter._private_key = TEST_PRIVATE_KEY
    adapter._display_name = "Chip"
    return adapter


# ── nostr_auth: BIP-340 / NIP-42 ──────────────────────────────────────────


def test_schnorr_sign_matches_official_bip340_vector_zero():
    signature = nostr_auth.schnorr_sign(
        bytes(32), TEST_PRIVATE_KEY, auxiliary_randomness=bytes(32)
    )
    assert nostr_auth.public_key_hex(TEST_PRIVATE_KEY).upper() == (
        "F9308A019258C31049344F85F89D5229B531C845836F99B08601F113BCE036F9"
    )
    assert signature.hex().upper() == (
        "E907831F80848D1069A5371B402410364BDF1C5F8307B0084C55F1CE2DCA8215"
        "25F66A4A85EA8B71E482A74F382D2CE5EBEEE8FDB2172F477DF4900D310536C0"
    )


def test_decode_private_key_rejects_bad_input():
    with pytest.raises(ValueError):
        nostr_auth.decode_private_key("not-a-key")
    with pytest.raises(ValueError):
        nostr_auth.decode_private_key("00" * 32)  # zero — outside range
    with pytest.raises(ValueError):
        nostr_auth.decode_private_key("nsec1qqqqqqqq")  # bad checksum/length


def test_build_auth_event_shape_and_owner_tag():
    tag = json.dumps(["auth", "b" * 64, "", "c" * 128])
    event = nostr_auth.build_auth_event(
        private_key=TEST_PRIVATE_KEY,
        challenge="challenge-1",
        relay_url="wss://relay.example",
        auth_tag_json=tag,
        created_at=1_700_000_000,
        auxiliary_randomness=bytes(32),
    )
    assert event["kind"] == 22242
    assert ["relay", "wss://relay.example"] in event["tags"]
    assert ["challenge", "challenge-1"] in event["tags"]
    assert ["auth", "b" * 64, "", "c" * 128] in event["tags"]
    assert len(bytes.fromhex(event["sig"])) == 64
    assert event["pubkey"] == nostr_auth.public_key_hex(TEST_PRIVATE_KEY)


# ── Adapter WS wiring ─────────────────────────────────────────────────────


class _FakeWebSocket:
    """Replays a NIP-42 handshake: AUTH challenge, then OK for the reply."""

    def __init__(self):
        self.sent = []

    async def recv(self):
        if self.sent:
            auth_event = self.sent[0][1]
            return json.dumps(["OK", auth_event["id"], True, "authenticated"])
        return json.dumps(["AUTH", "relay-challenge"])

    async def send(self, raw):
        self.sent.append(json.loads(raw))


# ── _websocket_loop: read-idle watchdog (#98097) ──────────────────────────


class _ScriptedWebSocket(_FakeWebSocket):
    """A connect() target whose event frames come from a scripted behavior.

    The auth handshake is the relay's (inherited from _FakeWebSocket); after
    it, each ``__anext__`` delegates to ``anext_behavior`` — a coroutine
    function returning the next raw frame or raising StopAsyncIteration for
    a clean close.
    """

    def __init__(self, anext_behavior, ping_behavior=None):
        super().__init__()
        self._anext_behavior = anext_behavior
        self._ping_behavior = ping_behavior
        self.exited = False
        self.ping_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        self.exited = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._anext_behavior()

    async def ping(self, *args, **kwargs):
        self.ping_count += 1
        behavior = self._ping_behavior
        if callable(behavior):
            res = behavior()
            if asyncio.iscoroutine(res):
                res = await res
        else:
            res = behavior

        if isinstance(res, Exception):
            raise res
        if isinstance(res, type) and issubclass(res, Exception):
            raise res()
        if res == "timeout":
            fut = asyncio.get_running_loop().create_future()
            fut.set_exception(TimeoutError("ping timed out"))
            return fut
        if res is not None:
            return res

        fut = asyncio.get_running_loop().create_future()
        fut.set_result(b"")
        return fut


@pytest.mark.asyncio
async def test_websocket_loop_reconnects_when_read_goes_silent(monkeypatch, caplog):
    """A relay close the transport never surfaces must not park the loop.

    Reproduces the #98097 shape: a socket stuck in CLOSE_WAIT yields no
    frame and no error, so without a read-side bound the loop would wait
    forever while the gateway keeps reporting "connected". The receive here
    also ignores cancellation (#112049), which held the bound hostage as long
    as it was an ``asyncio.wait_for``.
    """
    import logging

    adapter = _make_adapter()
    monkeypatch.setattr(_buzz_mod, "_WS_READ_IDLE_TIMEOUT", 0.05)
    caplog.set_level(logging.WARNING)
    states = []
    monkeypatch.setattr(adapter, "_write_runtime_status_safe", lambda status, **kw: states.append(kw["platform_state"]))

    sockets = []
    release_parked_receive = asyncio.Event()

    async def dead_anext():
        # Some transports do not acknowledge cancellation while their receive
        # call is parked.  ``asyncio.wait_for`` then waits for this coroutine
        # to finish, so its own timeout cannot return.
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release_parked_receive.wait()
            raise

    def fake_connect(*args, **kwargs):
        ws = _ScriptedWebSocket(dead_anext, ping_behavior=ConnectionResetError("CLOSE_WAIT"))
        sockets.append(ws)
        return ws

    import websockets as _ws_mod

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    try:
        deadline = time.monotonic() + 5.0
        while len(sockets) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
    finally:
        release_parked_receive.set()
        task.cancel()
        try:
            await asyncio.wait_for(task, 5.0)
        except (TimeoutError, asyncio.CancelledError):
            pass

    assert len(sockets) >= 2, "idle read watchdog did not force a reconnect"
    assert sockets[0].exited, "the silent connection was not closed before reconnecting"
    assert any("went silent" in record.message for record in caplog.records)
    assert states[:2] == ["retrying", "connected"], f"health must flip to retrying and back, got {states}"


@pytest.mark.asyncio
async def test_websocket_loop_reconnects_when_discovery_send_sees_closed_socket(monkeypatch):
    """A send-side ConnectionClosed proves the socket is dead even while the read is parked.

    #112049: the discovery sweep logged ``ConnectionClosedError`` for hours while
    ``_ws_read_loop`` sat on a receive that never returned; the sweep must end the
    connection so the reconnect path runs instead of retrying next tick forever.
    """
    from websockets.exceptions import ConnectionClosedError

    adapter = _make_adapter()
    adapter.poll_interval = 0.02
    monkeypatch.setattr(_buzz_mod, "_MIN_POLL_INTERVAL", 0.02)
    monkeypatch.setattr(_buzz_mod, "_DM_DISCOVERY_EVERY", 1)
    monkeypatch.setattr(_buzz_mod, "_WS_READ_IDLE_TIMEOUT", 30.0)  # far away: only the send side can end this

    sockets = []

    async def silent_anext():
        sockets[-1].dead = True  # the read loop is now parked; the relay side is gone
        await asyncio.Event().wait()

    async def rediscover(websocket, subscriptions):
        await websocket.send(json.dumps(["REQ", "hermes-buzz-dm-1", {}]))

    monkeypatch.setattr(adapter, "_rediscover_and_subscribe", rediscover)

    def fake_connect(*args, **kwargs):
        ws = _ScriptedWebSocket(silent_anext)
        ws.dead = False
        real_send = ws.send

        async def send(raw):
            if ws.dead:
                raise ConnectionClosedError(None, None)
            await real_send(raw)

        ws.send = send
        sockets.append(ws)
        return ws

    import websockets as _ws_mod

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    try:
        deadline = time.monotonic() + 5.0
        while len(sockets) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
        try:
            await asyncio.wait_for(task, 5.0)
        except (TimeoutError, asyncio.CancelledError):
            pass

    assert len(sockets) >= 2, "a closed socket seen by the discovery sweep did not force a reconnect"
    assert sockets[0].exited, "the dead connection was not closed before reconnecting"


@pytest.mark.asyncio
async def test_websocket_loop_backs_off_and_publishes_retrying_on_clean_relay_close(monkeypatch):
    """A relay that accepts, then cleanly closes after subscribe, is a disconnect like any other.

    StopAsyncIteration used to return from the read loop without raising, so the
    loop reconnected in a hot loop with no backoff and health stayed "connected".
    """
    adapter = _make_adapter()
    states = []
    monkeypatch.setattr(adapter, "_write_runtime_status_safe", lambda status, **kw: states.append(kw["platform_state"]))

    async def clean_close():
        raise StopAsyncIteration

    sockets = []

    def fake_connect(*args, **kwargs):
        ws = _ScriptedWebSocket(clean_close)
        sockets.append(ws)
        return ws

    import websockets as _ws_mod

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    try:
        await asyncio.sleep(0.3)
    finally:
        task.cancel()
        try:
            await asyncio.wait_for(task, 5.0)
        except (TimeoutError, asyncio.CancelledError):
            pass

    assert len(sockets) == 1, f"clean close must back off before reconnecting, got {len(sockets)} connects in 0.3s"
    assert sockets[0].exited, "the closed connection was not exited before backing off"
    assert states == ["retrying"], f"a clean relay close must publish retrying, got {states}"


@pytest.mark.asyncio
async def test_websocket_loop_idle_silent_channel_keeps_connection_alive_when_ping_succeeds(monkeypatch, caplog):
    """A silent channel with responsive keepalive ping remains connected without warnings."""
    import logging

    adapter = _make_adapter()
    monkeypatch.setattr(_buzz_mod, "_WS_READ_IDLE_TIMEOUT", 0.05)
    caplog.set_level(logging.DEBUG)

    sockets = []

    async def silent_channel():
        await asyncio.Event().wait()  # no data frames

    def fake_connect(*args, **kwargs):
        ws = _ScriptedWebSocket(silent_channel)
        sockets.append(ws)
        return ws

    import websockets as _ws_mod

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    try:
        for _ in range(20):
            if sockets and sockets[0].ping_count >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(sockets) == 1, f"expected 1 persistent connection, got {len(sockets)}"
        assert not sockets[0].exited, "connection should still be open while loop is running"
        assert sockets[0].ping_count >= 2, f"expected at least 2 ping probes, got {sockets[0].ping_count}"
    finally:
        task.cancel()
        try:
            await asyncio.wait_for(task, 5.0)
        except (asyncio.CancelledError, TimeoutError):
            pass

    assert sockets[0].exited, "connection should be closed cleanly after cancellation"
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert not warnings, f"expected no WARNING logs, got: {[w.message for w in warnings]}"
    assert any("keepalive probe succeeded" in r.message for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ping_behavior",
    [
        ConnectionResetError("transport closed during ping"),
        RuntimeError("ping failure"),
        "timeout",
    ],
)
async def test_websocket_loop_reconnects_when_ping_fails_or_times_out(monkeypatch, caplog, ping_behavior):
    """When ping() fails or times out during read idle, ConnectionError triggers reconnect."""
    import logging

    adapter = _make_adapter()
    monkeypatch.setattr(_buzz_mod, "_WS_READ_IDLE_TIMEOUT", 0.05)
    caplog.set_level(logging.WARNING)

    sockets = []

    async def dead_anext():
        await asyncio.Event().wait()

    def fake_connect(*args, **kwargs):
        ws = _ScriptedWebSocket(dead_anext, ping_behavior=ping_behavior)
        sockets.append(ws)
        return ws

    import websockets as _ws_mod

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    try:
        deadline = time.monotonic() + 5.0
        while len(sockets) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
        try:
            await asyncio.wait_for(task, 5.0)
        except (asyncio.CancelledError, TimeoutError):
            pass

    assert len(sockets) >= 2, "failed/timed-out ping probe did not force a reconnect"
    assert sockets[0].exited, "the failed connection was not closed before reconnecting"
    assert any("keepalive probe failed" in r.message for r in caplog.records)
    assert any("went silent" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_websocket_loop_dispatches_frames_and_closes_cleanly(monkeypatch):
    """The watchdog refactor preserves the healthy path: frames dispatch to
    _handle_event and a server-side close (StopAsyncIteration) exits the
    connection cleanly before the loop reconnects."""
    adapter = _make_adapter()
    adapter._channel_state = {CHANNEL: {"last_ts": 1, "seen": {}}}

    handled = []

    async def record_handle_event(channel_id, state, event):
        handled.append((channel_id, event))

    monkeypatch.setattr(adapter, "_handle_event", record_handle_event)

    frames = iter(
        [
            json.dumps(
                ["EVENT", "hermes-buzz-0", {"id": "e1", "kind": 9, "created_at": 2, "content": "hi"}]
            ),
        ]
    )

    async def scripted_anext():
        try:
            return next(frames)
        except StopIteration:
            raise StopAsyncIteration from None

    sockets = []

    def fake_connect(*args, **kwargs):
        # Second connect ends the loop: CancelledError re-raises out of the
        # loop's except-order, unlike a regular Exception which would retry.
        if len(sockets) == 1:
            raise asyncio.CancelledError()
        ws = _ScriptedWebSocket(scripted_anext)
        sockets.append(ws)
        return ws

    import websockets as _ws_mod

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10.0)

    assert sockets[0].exited, "clean close did not exit the async-with block"
    assert handled and handled[0][0] == CHANNEL
    assert handled[0][1]["id"] == "e1"


@pytest.mark.asyncio
async def test_websocket_auth_raises_on_rejection():
    adapter = _make_adapter()

    class RejectingWs(_FakeWebSocket):
        async def recv(self):
            if self.sent:
                auth_event = self.sent[0][1]
                return json.dumps(["OK", auth_event["id"], False, "denied"])
            return json.dumps(["AUTH", "relay-challenge"])

    with pytest.raises(ConnectionError):
        await adapter._authenticate_websocket(RejectingWs())


@pytest.mark.asyncio
async def test_websocket_auth_uses_credentials_owner_tag():
    adapter = _make_adapter()
    adapter._auth_tag = json.dumps(["auth", "b" * 64, "", "c" * 128])
    websocket = _FakeWebSocket()
    await adapter._authenticate_websocket(websocket)
    assert ["auth", "b" * 64, "", "c" * 128] in websocket.sent[0][1]["tags"]

# ── CLOSED frame handling ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_websocket_loop_drops_restricted_channel_without_reconnect():
    """A CLOSED frame with 'restricted: not a channel member' must silently
    drop the offending subscription and continue — not raise ConnectionError
    and trigger a reconnect loop.

    Regression test for the 1.6 s flood caused by the relay immediately
    rejecting a private-channel subscription.
    """
    import sys
    from unittest.mock import patch, MagicMock
    from contextlib import asynccontextmanager

    adapter = _make_adapter(extra={"channels": [CHANNEL]})
    adapter._channel_state[CHANNEL] = {"chat_type": "group", "last_ts": 0, "seen": {}}
    adapter._ws_ready = asyncio.Event()

    sub_id = "hermes-buzz-0"
    messages = [json.dumps(["CLOSED", sub_id, "restricted: not a channel member"])]
    idx = 0

    class _FakeWs:
        sent = []

        async def send(self, raw):
            self.sent.append(json.loads(raw))

        def __aiter__(self):
            return self

        async def __anext__(self):
            nonlocal idx
            if idx < len(messages):
                val = messages[idx]
                idx += 1
                return val
            # Stall so the task stays alive for our assertions.
            await asyncio.sleep(10)
            raise StopAsyncIteration

    @asynccontextmanager
    async def _fake_connect(*_a, **_kw):
        yield _FakeWs()

    async def _noop_auth(self_inner, ws):
        pass

    async def _noop_subscribe(self_inner, ws):
        return {sub_id: CHANNEL}

    fake_ws_mod = MagicMock()
    fake_ws_mod.connect = _fake_connect

    with (
        patch.dict(sys.modules, {"websockets": fake_ws_mod}),
        patch.object(type(adapter), "_authenticate_websocket", _noop_auth),
        patch.object(type(adapter), "_subscribe_websocket", _noop_subscribe),
    ):
        adapter._ws_ready = asyncio.Event()
        adapter._ws_ready.set()
        adapter._ws_active = True
        task = asyncio.create_task(adapter._websocket_loop())
        await asyncio.sleep(0.1)

    assert CHANNEL in adapter._restricted_channels, (
        "restricted channel should be recorded in _restricted_channels"
    )
    assert CHANNEL not in adapter._channel_state, (
        "channel_state entry should be removed for a restricted channel"
    )
    assert not task.done(), "websocket_loop must not exit/reconnect on a restricted CLOSED"

    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


@pytest.mark.asyncio
async def test_websocket_loop_reconnects_on_non_restricted_closed():
    """A CLOSED frame that is NOT 'restricted' must NOT add the channel to
    _restricted_channels — it is a transient error and the loop should reconnect.
    """
    import sys
    from unittest.mock import patch, MagicMock
    from contextlib import asynccontextmanager

    adapter = _make_adapter(extra={"channels": [CHANNEL]})
    adapter._channel_state[CHANNEL] = {"chat_type": "group", "last_ts": 0, "seen": {}}

    sub_id = "hermes-buzz-0"
    messages = [json.dumps(["CLOSED", sub_id, "error: server shutting down"])]
    idx = 0

    class _FakeWs:
        sent = []

        async def send(self, raw):
            self.sent.append(json.loads(raw))

        def __aiter__(self):
            return self

        async def __anext__(self):
            nonlocal idx
            if idx < len(messages):
                val = messages[idx]
                idx += 1
                return val
            await asyncio.sleep(10)
            return json.dumps(["NOTICE", "stall"])

    @asynccontextmanager
    async def _fake_connect(*_a, **_kw):
        yield _FakeWs()

    async def _noop_auth(self_inner, ws):
        pass

    async def _noop_subscribe(self_inner, ws):
        return {sub_id: CHANNEL}

    fake_ws_mod = MagicMock()
    fake_ws_mod.connect = _fake_connect

    with (
        patch.dict(sys.modules, {"websockets": fake_ws_mod}),
        patch.object(type(adapter), "_authenticate_websocket", _noop_auth),
        patch.object(type(adapter), "_subscribe_websocket", _noop_subscribe),
    ):
        adapter._ws_ready = asyncio.Event()
        adapter._ws_ready.set()
        adapter._ws_active = True
        task = asyncio.create_task(adapter._websocket_loop())
        await asyncio.sleep(0.1)

    assert CHANNEL not in adapter._restricted_channels, (
        "non-restricted CLOSED must not add channel to _restricted_channels"
    )

    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


def test_restricted_channels_skipped_during_subscribe():
    """Channels in _restricted_channels are not re-subscribed on reconnect."""
    adapter = _make_adapter()
    adapter._channel_state[CHANNEL] = {"chat_type": "group", "last_ts": 0, "seen": {}}
    adapter._restricted_channels.add(CHANNEL)

    class _CountingWs:
        sent = []

        async def send(self, raw):
            self.sent.append(json.loads(raw))

    async def _run():
        ws = _CountingWs()
        result = await adapter._subscribe_websocket(ws)
        return ws.sent, result

    sent, subs = asyncio.get_event_loop().run_until_complete(_run())

    assert CHANNEL not in subs.values(), (
        "restricted channel must not appear in subscriptions dict"
    )
    req_channels = [
        frame[2].get("#h", [])
        for frame in sent
        if isinstance(frame, list) and frame[0] == "REQ"
    ]
    assert all(CHANNEL not in ch_list for ch_list in req_channels), (
        "restricted channel must not be sent in any REQ frame"
    )


# ── Fresh-conversation subscription window (#78429) ────────────────────────


@pytest.mark.asyncio
async def test_new_subscription_without_high_water_mark_has_no_since_floor():
    """A conversation adopted mid-run (last_ts == 0) must NOT subscribe with
    `since ≈ now` — that drops the message that created the conversation
    (#78429). It must request from the beginning with a bounded limit."""
    adapter = _make_adapter()
    adapter._channel_state[CHANNEL] = {"chat_type": "dm", "last_ts": 0, "seen": {}}

    class _Ws:
        def __init__(self):
            self.sent = []

        async def send(self, raw):
            self.sent.append(json.loads(raw))

    ws = _Ws()
    await adapter._send_channel_subscription(ws, "hermes-buzz-dm-1", CHANNEL)
    assert len(ws.sent) == 1
    req_filter = ws.sent[0][2]
    assert "since" not in req_filter, (
        "fresh conversation must not have a since floor (drops the opening message)"
    )
    assert req_filter.get("limit") == _buzz_mod._FETCH_LIMIT
    assert req_filter["#h"] == [CHANNEL]


@pytest.mark.asyncio
async def test_seeded_subscription_resumes_from_high_water_mark():
    """A channel with a real high-water mark keeps the since-resume contract
    (last_ts - 1, same-second overlap de-duped by id)."""
    adapter = _make_adapter()
    adapter._channel_state[CHANNEL] = {"chat_type": "group", "last_ts": 1_700_000_000, "seen": {}}

    class _Ws:
        def __init__(self):
            self.sent = []

        async def send(self, raw):
            self.sent.append(json.loads(raw))

    ws = _Ws()
    await adapter._send_channel_subscription(ws, "hermes-buzz-0", CHANNEL)
    req_filter = ws.sent[0][2]
    assert req_filter["since"] == 1_699_999_999
    assert "limit" not in req_filter


# ── Membership-rejection phrasing (#97502 composed into #76850) ────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail",
    [
        "restricted: not a channel member",
        "not a channel member",
        "auth-required: subscription needs auth",
    ],
)
async def test_closed_membership_phrases_prune_without_reconnect(detail):
    """Every production-observed membership-rejection phrasing (#76850,
    #97502) prunes the subscription instead of tearing down the socket."""
    import sys
    from unittest.mock import patch, MagicMock
    from contextlib import asynccontextmanager

    adapter = _make_adapter(extra={"channels": [CHANNEL]})
    adapter._channel_state[CHANNEL] = {"chat_type": "group", "last_ts": 0, "seen": {}}

    sub_id = "hermes-buzz-0"
    messages = [json.dumps(["CLOSED", sub_id, detail])]
    idx = 0

    class _FakeWs:
        async def send(self, raw):
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            nonlocal idx
            if idx < len(messages):
                val = messages[idx]
                idx += 1
                return val
            await asyncio.sleep(10)
            raise StopAsyncIteration

    @asynccontextmanager
    async def _fake_connect(*_a, **_kw):
        yield _FakeWs()

    async def _noop_auth(self_inner, ws):
        pass

    async def _noop_subscribe(self_inner, ws):
        return {sub_id: CHANNEL}

    fake_ws_mod = MagicMock()
    fake_ws_mod.connect = _fake_connect

    with (
        patch.dict(sys.modules, {"websockets": fake_ws_mod}),
        patch.object(type(adapter), "_authenticate_websocket", _noop_auth),
        patch.object(type(adapter), "_subscribe_websocket", _noop_subscribe),
    ):
        adapter._ws_ready = asyncio.Event()
        adapter._ws_ready.set()
        task = asyncio.create_task(adapter._websocket_loop())
        await asyncio.sleep(0.1)

    assert CHANNEL in adapter._restricted_channels
    assert CHANNEL not in adapter._channel_state
    assert not task.done(), "membership rejection must not reconnect the socket"

    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


@pytest.mark.asyncio
async def test_restricted_channel_not_readopted_by_discovery():
    """The live-discovery paths must skip _restricted_channels; otherwise the
    next sweep silently re-adds the channel and re-triggers the rejection
    (the re-adoption hole flagged in the #76850 review)."""
    adapter = _make_adapter()
    adapter._restricted_channels.add(CHANNEL)

    calls = []

    async def scripted_cli(args, *, input_text=None):
        calls.append(list(args))
        if args[:2] == ["dms", "list"]:
            return 0, json.dumps([{"dm_id": CHANNEL}]), ""
        if args[:2] == ["channels", "list"]:
            return 0, json.dumps([{"channel_id": CHANNEL, "name": "DM", "description": ""}]), ""
        return 0, "[]", ""

    adapter._run_cli = scripted_cli
    await adapter._discover_dms(seed=False)
    assert CHANNEL not in adapter._channel_state, (
        "restricted channel must not be re-adopted by discovery"
    )


# ── WS periodic discovery (#93557 / #75107) ────────────────────────────────


@pytest.mark.asyncio
async def test_ws_discovery_loop_subscribes_newly_discovered_conversation(monkeypatch):
    """Without a kind-44100 membership event, the WS transport's periodic
    sweep must still find and subscribe a conversation opened mid-session
    (#93557)."""
    adapter = _make_adapter()
    adapter.poll_interval = 0.01

    new_dm = "0f0e0d0c-0b0a-4123-8123-cafecafecafe"

    async def fake_discover(*, seed):
        adapter._channel_state.setdefault(
            new_dm, {"chat_type": "dm", "last_ts": 0, "seen": {}}
        )

    monkeypatch.setattr(adapter, "_discover_dms", fake_discover)
    monkeypatch.setattr(_buzz_mod, "_MIN_POLL_INTERVAL", 0.01)

    class _Ws:
        def __init__(self):
            self.sent = []

        async def send(self, raw):
            self.sent.append(json.loads(raw))

    ws = _Ws()
    subscriptions = {"hermes-buzz-0": CHANNEL}
    task = asyncio.create_task(adapter._ws_discovery_loop(ws, subscriptions))
    try:
        deadline = time.monotonic() + 5.0
        while not ws.sent and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert new_dm in subscriptions.values(), "sweep did not subscribe the new conversation"
    req = ws.sent[0]
    assert req[0] == "REQ" and req[2]["#h"] == [new_dm]
    # Fresh conversation: no since floor (#78429 applies here too).
    assert "since" not in req[2]


@pytest.mark.asyncio
async def test_ws_discovery_task_cancelled_when_connection_exits(monkeypatch):
    """The companion discovery task must not outlive its connection."""
    adapter = _make_adapter()
    adapter.poll_interval = 10.0  # sweep never fires; we only test lifecycle
    adapter._channel_state = {CHANNEL: {"chat_type": "group", "last_ts": 1, "seen": {}}}

    started = []
    real_create_task = asyncio.create_task

    def tracking_create_task(coro, **kw):
        t = real_create_task(coro, **kw)
        if "_ws_discovery_loop" in repr(coro):
            started.append(t)
        return t

    monkeypatch.setattr(asyncio, "create_task", tracking_create_task)

    async def closed_anext():
        raise StopAsyncIteration

    sockets = []

    def fake_connect(*args, **kwargs):
        if sockets:
            raise asyncio.CancelledError()
        ws = _ScriptedWebSocket(closed_anext)
        sockets.append(ws)
        return ws

    import websockets as _ws_mod

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = real_create_task(adapter._websocket_loop())
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10.0)

    assert started, "discovery task was never started with the connection"
    assert all(t.done() for t in started), "discovery task outlived its connection"


def test_websocket_keepalive_defaults_and_configuration():
    """Buzz WebSocket transport must default to WAN-friendly keepalive (30/60) and accept extra overrides."""
    adapter_default = _make_adapter()
    assert adapter_default.ws_ping_interval == 30.0
    assert adapter_default.ws_ping_timeout == 60.0
    assert adapter_default.ws_open_timeout == 30.0

    adapter_custom = _make_adapter(
        extra={
            "ws_ping_interval": 45,
            "ws_ping_timeout": 90,
            "ws_open_timeout": 50,
        }
    )
    assert adapter_custom.ws_ping_interval == 45.0
    assert adapter_custom.ws_ping_timeout == 90.0
    assert adapter_custom.ws_open_timeout == 50.0


@pytest.mark.asyncio
async def test_websocket_loop_passes_configured_keepalive_to_connect(monkeypatch):
    """_websocket_loop must pass ws_ping_interval, ws_ping_timeout, and ws_open_timeout to websockets.connect."""
    adapter = _make_adapter(
        extra={
            "ws_ping_interval": 42.0,
            "ws_ping_timeout": 84.0,
            "ws_open_timeout": 48.0,
        }
    )
    captured_kwargs = []

    def fake_connect(*args, **kwargs):
        captured_kwargs.append(kwargs)
        raise asyncio.CancelledError()

    import websockets as _ws_mod

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2.0)

    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["ping_interval"] == 42.0
    assert captured_kwargs[0]["ping_timeout"] == 84.0
    assert captured_kwargs[0]["open_timeout"] == 48.0


@pytest.mark.asyncio
async def test_websocket_app_keepalive_loop_sends_req_and_close():
    """_ws_keepalive_loop must periodically emit a lightweight REQ and CLOSE frame to reset Cloudflare idle timers."""
    adapter = _make_adapter(extra={"ws_app_keepalive_interval": 15.0})
    assert adapter.ws_app_keepalive_interval == 15.0

    # Shorten interval for the test loop
    adapter.ws_app_keepalive_interval = 0.02

    sent = []

    class MockWs:
        async def send(self, raw):
            sent.append(json.loads(raw))

    ws = MockWs()
    task = asyncio.create_task(adapter._ws_keepalive_loop(ws))
    try:
        deadline = time.monotonic() + 1.0
        while len(sent) < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert len(sent) >= 2
    assert sent[0] == ["REQ", _buzz_mod._WS_KEEPALIVE_SUB_ID, {"kinds": [0], "limit": 0}]
    assert sent[1] == ["CLOSE", _buzz_mod._WS_KEEPALIVE_SUB_ID]


@pytest.mark.asyncio
async def test_websocket_app_keepalive_closed_frame_ignored():
    """_handle_ws_message must not treat keepalive sub CLOSED frame as unexpected connection drop."""
    adapter = _make_adapter()
    subscriptions = {}

    # Must return cleanly without raising ConnectionError
    await adapter._handle_ws_message(None, subscriptions, ["CLOSED", _buzz_mod._WS_KEEPALIVE_SUB_ID, ""])
    await adapter._handle_ws_message(None, subscriptions, ["EOSE", _buzz_mod._WS_KEEPALIVE_SUB_ID])


# ── WS-4b: ws_reconnect deep module, observability, jitter & 4 audit fixes ─


def _load_ws_reconnect():
    ws_path = _Path(_buzz_mod.__file__).with_name("ws_reconnect.py")
    assert ws_path.is_file(), f"missing sibling module {ws_path}"
    spec = _ilu.spec_from_file_location("plugin_adapter_buzz_ws_reconnect_test", ws_path)
    assert spec is not None and spec.loader is not None
    mod = _ilu.module_from_spec(spec)
    import sys as _sys

    _sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_invalid_status(code: int):
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    phrases = {401: "Unauthorized", 403: "Forbidden", 429: "Too Many Requests", 502: "Bad Gateway", 503: "Service Unavailable"}
    return InvalidStatus(Response(code, phrases.get(code, "Error"), Headers()))


def test_classify_ws_disconnect_taxonomy_and_tight_auth_guard():
    from gateway.status_report.public import public_platform_entry
    from websockets.exceptions import ConnectionClosedError

    ws_reconnect = _load_ws_reconnect()
    classify = ws_reconnect.classify_ws_disconnect

    class _LegacyInvalidStatus(Exception):
        def __init__(self, status_code: int):
            super().__init__(f"status {status_code}")
            self.status_code = status_code

    cases = [
        (_make_invalid_status(502), "ws_handshake_http_5xx"),
        (_make_invalid_status(503), "ws_handshake_http_5xx"),
        (_LegacyInvalidStatus(504), "ws_handshake_http_5xx"),
        (RuntimeError("server rejected WebSocket connection: HTTP 502"), "ws_handshake_http_5xx"),
        (_make_invalid_status(429), "ws_handshake_http_4xx"),
        (_LegacyInvalidStatus(400), "ws_handshake_http_4xx"),
        (_make_invalid_status(401), "ws_auth_failed"),
        (_make_invalid_status(403), "ws_auth_failed"),
        (ConnectionError("Buzz relay did not send a NIP-42 AUTH challenge"), "ws_auth_failed"),
        (ConnectionError("Buzz WebSocket AUTH rejected: blocked"), "ws_auth_failed"),
        (ConnectionError("Buzz WebSocket AUTH failed: authentication failed"), "ws_auth_failed"),
        # Audit Fix (d): idle watchdog and relay CLOSED ConnectionErrors MUST NOT classify as ws_auth_failed
        (
            ConnectionError("no WebSocket frame for 300s and keepalive probe failed; connection went silent"),
            "ws_idle_timeout",
        ),
        (ConnectionError("relay closed the WebSocket"), "ws_relay_closed"),
        (ConnectionError("subscription closed"), "ws_relay_closed"),
        (ConnectionError("error: server shutting down"), "ws_relay_closed"),
        (TimeoutError(), "ws_handshake_timeout"),
        (RuntimeError("opening handshake timed out"), "ws_handshake_timeout"),
        (ConnectionClosedError(None, None), "ws_connection_closed"),
        (RuntimeError("no close frame received or sent"), "ws_connection_closed"),
        (ConnectionRefusedError("Connection refused"), "ws_network_error"),
        (OSError(101, "Network is unreachable"), "ws_network_error"),
        (ValueError("unexpected frame state"), "ws_disconnect"),
    ]

    seen_codes = set()
    for exc, expected in cases:
        code = classify(exc)
        assert code == expected, f"{exc!r} classified as {code!r}, expected {expected!r}"
        seen_codes.add(code)
        projected = public_platform_entry({"state": "retrying", "error_code": code})
        assert projected.get("error_code") == code, f"public_platform_entry rejected {code!r}"

    assert seen_codes == {
        "ws_handshake_http_5xx",
        "ws_handshake_http_4xx",
        "ws_auth_failed",
        "ws_idle_timeout",
        "ws_handshake_timeout",
        "ws_relay_closed",
        "ws_connection_closed",
        "ws_network_error",
        "ws_disconnect",
    }


def test_sanitize_ws_error_redacts_secrets_strips_controls_and_bounds_length():
    ws_reconnect = _load_ws_reconnect()
    sanitize = ws_reconnect.sanitize_ws_error

    assert sanitize(TimeoutError()) == "TimeoutError"

    raw = (
        "failed\r\n\tconnecting to wss://user:supersecret@buzz.ptdev.vip/ws?token=abc123&sig=xyz "
        "with key nsec1vl029mgpspedva04g90vltkh6fvh240zqtv9k0t9af8935ke9laqsnlfe5 "
        "and hex " + ("ab" * 32) + " " + ("x" * 300)
    )
    cleaned = sanitize(RuntimeError(raw))
    assert len(cleaned) <= 240
    assert cleaned.endswith("...")
    assert "\n" not in cleaned and "\r" not in cleaned and "\t" not in cleaned
    assert "supersecret" not in cleaned
    assert "abc123" not in cleaned
    assert "nsec1vl029" not in cleaned
    assert ("ab" * 32) not in cleaned


def test_compute_backoff_delay_bounded_jitter_invariants():
    ws_reconnect = _load_ws_reconnect()
    compute = ws_reconnect.compute_backoff_delay

    assert compute(1, rng=lambda: 0.0) == pytest.approx(0.75)
    assert compute(1, rng=lambda: 0.5) == pytest.approx(1.0)
    assert compute(1, rng=lambda: 1.0) == pytest.approx(1.25)

    for attempt in range(1, 9):
        base = min(1.0 * (2 ** (attempt - 1)), 30.0)
        low_bound = 0.75 * base
        high_bound = min(1.25 * base, 30.0)
        for sample in (-0.5, 0.0, 0.25, 0.5, 0.75, 1.0, 1.5):
            delay = compute(attempt, rng=lambda s=sample: s)
            assert low_bound <= delay <= high_bound
            assert delay <= 30.0


def test_ws_reconnect_tracker_metrics_retrying_since_and_min_stable_dwell():
    from datetime import UTC, datetime

    ws_reconnect = _load_ws_reconnect()
    tracker = ws_reconnect.WsReconnectTracker(min_stable_s=15.0)

    t0 = datetime(2026, 12, 16, 0, 0, 0, tzinfo=UTC)
    assert tracker.ever_connected is False
    # Initial startup connect (even after pre-connect failures) is a no-op for recovery report
    tracker.record_disconnect(_make_invalid_status(502), now_mono=99.0, now_utc=t0)
    assert tracker.record_connected(now_mono=100.0, now_utc=t0) is None
    assert tracker.ever_connected is True
    assert tracker.snapshot_metrics()["reconnect_count"] == 0
    assert tracker.snapshot_metrics()["consecutive_failures"] == 0

    # Outage 1: abrupt drop + 2x HTTP 502
    d1 = tracker.record_disconnect(
        RuntimeError("no close frame received or sent"),
        now_mono=120.0,
        now_utc=datetime(2026, 12, 16, 0, 0, 20, tzinfo=UTC),
    )
    assert (d1.error_code, d1.attempt) == ("ws_connection_closed", 1)
    first_retrying_since = d1.retrying_since
    assert first_retrying_since is not None

    d2 = tracker.record_disconnect(
        _make_invalid_status(502),
        now_mono=121.0,
        now_utc=datetime(2026, 12, 16, 0, 0, 21, tzinfo=UTC),
    )
    d3 = tracker.record_disconnect(
        _make_invalid_status(502),
        now_mono=123.0,
        now_utc=datetime(2026, 12, 16, 0, 0, 23, tzinfo=UTC),
    )
    assert (d2.error_code, d2.attempt, d2.retrying_since) == ("ws_handshake_http_5xx", 2, first_retrying_since)
    assert (d3.error_code, d3.attempt, d3.retrying_since) == ("ws_handshake_http_5xx", 3, first_retrying_since)
    assert tracker.snapshot_metrics()["consecutive_failures"] == 3

    # Recovery 1 at mono=127.25
    rec1 = tracker.record_connected(
        now_mono=127.25,
        now_utc=datetime(2026, 12, 16, 0, 0, 27, tzinfo=UTC),
    )
    assert rec1 is not None
    assert rec1.attempts == 3
    assert rec1.downtime_s == pytest.approx(7.25)
    assert rec1.last_error_code == "ws_handshake_http_5xx"
    assert tracker.retrying_since is None
    snap1 = tracker.snapshot_metrics()
    assert snap1["reconnect_count"] == 1
    assert snap1["consecutive_failures"] == 0
    assert snap1["last_disconnect_code"] == "ws_handshake_http_5xx"
    assert snap1["last_downtime_s"] == pytest.approx(7.25)

    # Audit Fix (a): rapid post-auth drop after only 4.0s (< min_stable_s=15.0) MUST NOT reset backoff
    d_flap = tracker.record_disconnect(
        RuntimeError("no close frame received or sent"),
        now_mono=131.25,
        now_utc=datetime(2026, 12, 16, 0, 0, 31, tzinfo=UTC),
    )
    assert d_flap.attempt == 4
    assert tracker.next_backoff_delay(rng=lambda: 0.5) == pytest.approx(8.0)

    rec2 = tracker.record_connected(
        now_mono=139.25,
        now_utc=datetime(2026, 12, 16, 0, 0, 39, tzinfo=UTC),
    )
    assert rec2 is not None and rec2.attempts == 4

    # Dwell >= 15.0s (mono=160.0 -> 20.75s stable) resets backoff to attempt 1
    d_fresh = tracker.record_disconnect(
        RuntimeError("no close frame received or sent"),
        now_mono=160.0,
        now_utc=datetime(2026, 12, 16, 0, 1, 0, tzinfo=UTC),
    )
    assert d_fresh.attempt == 1
    assert tracker.next_backoff_delay(rng=lambda: 0.5) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_websocket_loop_http_502_burst_degraded_status_metrics_recovery_warning_and_since_resume(
    monkeypatch, caplog
):
    import logging
    import websockets as _ws_mod
    from websockets.exceptions import ConnectionClosedError

    adapter = _make_adapter()
    adapter._channel_state = {CHANNEL: {"chat_type": "group", "last_ts": 1_700_000_500, "seen": {}}}
    caplog.set_level(logging.INFO)

    status_updates = []
    monkeypatch.setattr(
        adapter,
        "_write_runtime_status_safe",
        lambda context, **kw: status_updates.append((context, kw)),
    )

    sleeps = []
    real_sleep = asyncio.sleep

    async def fast_sleep(delay):
        if delay >= 10.0:
            await asyncio.Event().wait()
            return
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    reconnected = asyncio.Event()
    connect_calls = 0
    subscribed_filters = []

    def fake_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        call_no = connect_calls
        if call_no == 1:
            async def drop_after_connect():
                raise ConnectionClosedError(None, None)

            ws = _ScriptedWebSocket(drop_after_connect)
            orig_send = ws.send

            async def capture_send(raw):
                msg = json.loads(raw)
                if isinstance(msg, list) and msg and msg[0] == "REQ" and msg[1].startswith("hermes-buzz-"):
                    subscribed_filters.append((call_no, msg[2]))
                await orig_send(raw)

            ws.send = capture_send
            return ws
        if call_no in (2, 3):
            class _RejectCtx:
                async def __aenter__(self):
                    raise _make_invalid_status(502)

                async def __aexit__(self, *exc_info):
                    return False

            return _RejectCtx()

        async def park_connected():
            reconnected.set()
            await asyncio.Event().wait()

        ws = _ScriptedWebSocket(park_connected)
        orig_send = ws.send

        async def capture_send_recovered(raw):
            msg = json.loads(raw)
            if isinstance(msg, list) and msg and msg[0] == "REQ" and msg[1].startswith("hermes-buzz-"):
                subscribed_filters.append((call_no, msg[2]))
            await orig_send(raw)

        ws.send = capture_send_recovered
        return ws

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    try:
        await asyncio.wait_for(reconnected.wait(), 5.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    retrying_updates = [kw for ctx, kw in status_updates if kw.get("platform_state") == "retrying"]
    connected_updates = [kw for ctx, kw in status_updates if kw.get("platform_state") == "connected"]
    assert len(retrying_updates) == 3
    assert [u["error_code"] for u in retrying_updates] == [
        "ws_connection_closed",
        "ws_handshake_http_5xx",
        "ws_handshake_http_5xx",
    ]
    assert retrying_updates[0]["retrying_since"] is not None
    assert retrying_updates[1]["retrying_since"] == retrying_updates[0]["retrying_since"]
    assert retrying_updates[2]["retrying_since"] == retrying_updates[0]["retrying_since"]
    assert [u["platform_transport_metrics"]["consecutive_failures"] for u in retrying_updates] == [1, 2, 3]
    assert all(u["platform_metrics"] is None for u in retrying_updates)

    assert len(connected_updates) == 1
    recovered = connected_updates[0]
    assert recovered["error_code"] is None
    assert recovered["error_message"] is None
    assert recovered["retrying_since"] is None
    assert recovered["platform_metrics"] is None
    assert recovered["platform_transport_metrics"]["reconnect_count"] == 1
    assert recovered["platform_transport_metrics"]["consecutive_failures"] == 0
    assert recovered["platform_transport_metrics"]["last_disconnect_code"] == "ws_handshake_http_5xx"

    # Durable since cursor preserved across HTTP 502 burst
    channel_reqs = [flt for _, flt in subscribed_filters if flt.get("#h") == [CHANNEL]]
    assert len(channel_reqs) == 2
    assert channel_reqs[0]["since"] == 1_700_000_499
    assert channel_reqs[1]["since"] == 1_700_000_499

    # Multi-attempt recovery (attempts=3 >= 2) MUST emit WARNING
    recovery_warnings = [
        r for r in caplog.records if r.levelno == logging.WARNING and "WebSocket reconnected after 3 attempt(s)" in r.message
    ]
    assert len(recovery_warnings) == 1
    assert "ws_reconnect_recovered" in recovery_warnings[0].message
    assert "last_error_code=ws_handshake_http_5xx" in recovery_warnings[0].message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("simulated_downtime_s", "expected_level_name"),
    [
        (1.7, "INFO"),
        (6.2, "WARNING"),
    ],
)
async def test_websocket_loop_single_attempt_fast_recovery_logs_info_while_slow_single_attempt_logs_warning(
    monkeypatch, caplog, simulated_downtime_s, expected_level_name
):
    import logging
    import websockets as _ws_mod
    from websockets.exceptions import ConnectionClosedError

    adapter = _make_adapter()
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(adapter, "_write_runtime_status_safe", lambda *a, **kw: None)

    fake_mono = [500.0]
    adapter._ws_reconnect = _buzz_mod._ws_reconnect_mod.WsReconnectTracker(
        clock=lambda: fake_mono[0]
    )

    real_sleep = asyncio.sleep

    async def advancing_sleep(delay):
        if delay >= 10.0:
            await asyncio.Event().wait()
            return
        fake_mono[0] += simulated_downtime_s
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", advancing_sleep)

    reconnected = asyncio.Event()
    calls = 0

    def fake_connect(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            async def drop_once():
                fake_mono[0] += 20.0
                raise ConnectionClosedError(None, None)

            return _ScriptedWebSocket(drop_once)

        async def stay_up():
            reconnected.set()
            await asyncio.Event().wait()

        return _ScriptedWebSocket(stay_up)

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    try:
        await asyncio.wait_for(reconnected.wait(), 5.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    recovery_records = [r for r in caplog.records if "WebSocket reconnected after 1 attempt(s)" in r.message]
    assert len(recovery_records) == 1
    assert recovery_records[0].levelname == expected_level_name


@pytest.mark.asyncio
async def test_websocket_loop_initial_startup_retry_does_not_mark_degraded_or_emit_recovery_log(
    monkeypatch, caplog
):
    """Audit Fix (b): A transient handshake error BEFORE the first connection ever authenticates
    must retry cleanly without publishing premature degraded state or a false recovery log."""
    import logging
    import websockets as _ws_mod

    adapter = _make_adapter()
    adapter._ws_ready = asyncio.Event()
    caplog.set_level(logging.INFO)

    status_updates = []
    monkeypatch.setattr(
        adapter,
        "_write_runtime_status_safe",
        lambda context, **kw: status_updates.append((context, kw)),
    )

    real_sleep = asyncio.sleep

    async def fast_sleep(delay):
        if delay >= 10.0:
            await asyncio.Event().wait()
            return
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    calls = 0

    def fake_connect(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            class _RejectFirst:
                async def __aenter__(self):
                    raise _make_invalid_status(502)

                async def __aexit__(self, *exc_info):
                    return False

            return _RejectFirst()

        async def park():
            await asyncio.Event().wait()

        return _ScriptedWebSocket(park)

    monkeypatch.setattr(_ws_mod, "connect", fake_connect)

    task = asyncio.create_task(adapter._websocket_loop())
    try:
        await asyncio.wait_for(adapter._ws_ready.wait(), 5.0)
        await real_sleep(0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert calls == 2
    assert status_updates == [], f"initial startup retry must not publish degraded/connected early: {status_updates}"
    assert adapter._get_ws_reconnect().snapshot_metrics()["reconnect_count"] == 0
    assert not any("WebSocket reconnected" in r.message for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("keepalive_exc", [BrokenPipeError("broken pipe"), TimeoutError("send timed out")])
async def test_ws_keepalive_loop_reraises_oserror_and_timeout_error_to_tear_down_dead_socket(
    monkeypatch, keepalive_exc
):
    """Audit Fix (c): _ws_keepalive_loop must re-raise OSError and asyncio.TimeoutError rather than
    swallowing them at DEBUG."""
    adapter = _make_adapter()
    adapter.ws_app_keepalive_interval = 0.01

    real_sleep = asyncio.sleep

    async def fast_sleep(delay):
        if delay >= 10.0:
            await asyncio.Event().wait()
            return
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    class _BrokenWs:
        def __init__(self):
            self.attempts = 0

        async def send(self, _raw):
            self.attempts += 1
            if self.attempts > 3:
                raise asyncio.CancelledError("keepalive swallowed fatal error instead of re-raising")
            raise keepalive_exc

    with pytest.raises(type(keepalive_exc)):
        await adapter._ws_keepalive_loop(_BrokenWs())


def test_ws_reconnect_does_not_clobber_outbound_rest_degraded_status_or_new_instance(monkeypatch):
    """Audit Fix (d): object.__new__(BuzzAdapter) works without __init__, post-recovery DEGRADED_STATUS_CODE
    does not leak stale ws_* codes, and outbound send_path_degraded status is preserved on WS recovery."""
    bare = object.__new__(BuzzAdapter)
    bare.platform = _buzz_mod.Platform("buzz")
    bare._running = True
    bare._fatal_error_code = None
    bare._fatal_error_message = None
    bare._fatal_error_retryable = True

    updates = []
    monkeypatch.setattr(bare, "_write_runtime_status_safe", lambda ctx, **kw: updates.append((ctx, kw)))

    assert bare.DEGRADED_STATUS_CODE is None
    tracker = bare._get_ws_reconnect()
    tracker.record_connected(now_mono=0.0)
    tracker.record_disconnect(_make_invalid_status(502), now_mono=20.0)
    assert bare.DEGRADED_STATUS_CODE == "ws_handshake_http_5xx"

    # Once WS reconnects, DEGRADED_STATUS_CODE must no longer attribute unrelated degradation to stale ws_*
    tracker.record_connected(now_mono=22.0)
    assert bare.DEGRADED_STATUS_CODE is None

    # Simulate outbound REST/send path degraded while WS recovers
    bare._outbound_degraded_code = "rest_send_failed"
    bare._outbound_degraded_message = "outbound REST relay 503"
    monkeypatch.setattr(type(bare), "send_path_degraded", property(lambda self: bool(getattr(self, "_outbound_degraded_code", None))))

    bare._mark_connected()
    assert len(updates) == 1
    ctx, kw = updates[0]
    assert ctx == "connected_degraded"
    assert kw["platform_state"] == "retrying"
    assert kw["error_code"] == "rest_send_failed"
    assert kw["error_message"] == "outbound REST relay 503"
    assert "retrying_since" not in kw


def test_yaml_bridge_ws_tuning_keys_precedence_and_profile_scope_isolation(monkeypatch, tmp_path):
    import os as _os
    from agent import secret_scope as _ss
    from gateway.platforms import _shared as _plat_shared
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    ws_env_keys = (
        "BUZZ_WS_OPEN_TIMEOUT",
        "BUZZ_WS_PING_INTERVAL",
        "BUZZ_WS_PING_TIMEOUT",
        "BUZZ_WS_APP_KEEPALIVE_INTERVAL",
    )
    for key in ws_env_keys:
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(_plat_shared.bridged_env_marker(key), raising=False)

    launch_home = tmp_path / "launch"
    launch_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    monkeypatch.setattr(_ss, "is_multiplex_active", lambda: False)

    bridged = _buzz_mod._apply_yaml_config(
        {},
        {
            "extra": {
                "ws_open_timeout": 45,
                "ws_ping_interval": 25,
                "ws_ping_timeout": 75,
                "ws_app_keepalive_interval": 40,
            }
        },
    )
    assert _os.environ["BUZZ_WS_OPEN_TIMEOUT"] == "45"
    assert _os.environ["BUZZ_WS_PING_INTERVAL"] == "25"
    assert _os.environ["BUZZ_WS_PING_TIMEOUT"] == "75"
    assert _os.environ["BUZZ_WS_APP_KEEPALIVE_INTERVAL"] == "40"
    assert bridged["ws_open_timeout"] == 45
    assert bridged["ws_app_keepalive_interval"] == 40

    # Operator .env-over-YAML precedence (#109032) + BuzzAdapter env-over-extra precedence
    from hermes_cli import env_loader as _env_loader

    monkeypatch.setattr(_env_loader, "_LOADED_DOTENV_KEYS", set(_env_loader._LOADED_DOTENV_KEYS) | {"BUZZ_WS_PING_INTERVAL"})
    monkeypatch.setenv("BUZZ_WS_PING_INTERVAL", "19")
    monkeypatch.delenv(_plat_shared.bridged_env_marker("BUZZ_WS_PING_INTERVAL"), raising=False)
    _buzz_mod._apply_yaml_config({}, {"extra": {"ws_ping_interval": 55}})
    assert _os.environ["BUZZ_WS_PING_INTERVAL"] == "19"
    assert _make_adapter(extra={"ws_ping_interval": 55}).ws_ping_interval == 19.0

    # Secondary profile scope isolation: must not mutate os.environ
    for key in ws_env_keys:
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(_plat_shared.bridged_env_marker(key), raising=False)
    secondary_home = tmp_path / "secondary"
    secondary_home.mkdir()
    monkeypatch.setattr(_ss, "is_multiplex_active", lambda: True)
    scope_tok = _ss.set_secret_scope(_ss.build_profile_secret_scope(secondary_home, process_home=False))
    home_tok = set_hermes_home_override(str(secondary_home))
    try:
        scoped_bridged = _buzz_mod._apply_yaml_config(
            {},
            {"extra": {"ws_open_timeout": 50, "ws_app_keepalive_interval": 35}},
        )
    finally:
        reset_hermes_home_override(home_tok)
        _ss.reset_secret_scope(scope_tok)
    for key in ws_env_keys:
        assert key not in _os.environ
    assert scoped_bridged["ws_open_timeout"] == 50
    assert scoped_bridged["ws_app_keepalive_interval"] == 35


def test_buzz_status_writes_publish_transport_metrics_and_purge_legacy_metrics_from_gateway_state(
    monkeypatch, tmp_path
):
    from datetime import UTC, datetime
    from gateway import status as gw_status

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gw_status, "_runtime_status_state_path", None)
    monkeypatch.setattr(gw_status, "_runtime_status_state", None)

    # Simulate pre-upgrade gateway_state.json carrying legacy platforms.buzz.metrics.
    gw_status.write_runtime_status(
        gateway_state="running",
        platform="buzz",
        platform_state="connected",
        platform_metrics={"reconnect_count": 4, "consecutive_failures": 1},
    )
    assert "metrics" in gw_status.read_runtime_status()["platforms"]["buzz"]

    adapter = _make_adapter()
    adapter._runtime_status_platform_key = "buzz"
    tracker = adapter._get_ws_reconnect()
    tracker.record_connected(
        now_mono=10.0,
        now_utc=datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC),
    )
    tracker.record_disconnect(
        RuntimeError("no close frame received or sent"),
        now_mono=30.0,
        now_utc=datetime(2026, 12, 17, 12, 0, 20, tzinfo=UTC),
    )

    adapter._mark_degraded()
    assert gw_status._get_runtime_status_writer().flush(timeout=2.0)
    degraded_buzz = gw_status.read_runtime_status()["platforms"]["buzz"]
    assert "metrics" not in degraded_buzz
    assert degraded_buzz["transport_metrics"]["consecutive_failures"] == 1

    tracker.record_connected(
        now_mono=32.5,
        now_utc=datetime(2026, 12, 17, 12, 0, 22, tzinfo=UTC),
    )
    adapter._mark_connected(listener_base="wss://test.relay")
    assert gw_status._get_runtime_status_writer().flush(timeout=2.0)
    connected_buzz = gw_status.read_runtime_status()["platforms"]["buzz"]
    assert "metrics" not in connected_buzz
    assert connected_buzz["transport_metrics"]["reconnect_count"] == 1
    assert connected_buzz["transport_metrics"]["consecutive_failures"] == 0

