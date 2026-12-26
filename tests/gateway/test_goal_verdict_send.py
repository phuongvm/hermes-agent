"""Tests for gateway /goal verdict-message delivery.

The judge verdict message ("✓ Goal achieved", "⏸ budget exhausted", etc.)
must reach the user after each turn. Before this fix the code checked
``hasattr(adapter, "send_message")`` — but adapters expose ``send()``,
never ``send_message``, so the check always evaluated False and users
never saw verdicts. This test locks in the fix.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionEntry, SessionSource, build_session_key


@pytest.fixture()
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))

    from hermes_cli.goals import manager as goals
    goals._DB_CACHE.clear()
    # Pre-warm the SessionDB cache from this SYNC context. The tests call
    # GoalManager.set() on the event-loop thread, where _get_session_db()
    # refuses to construct SessionDB inline (loop-liveness guard) and only
    # waits _DB_BOOTSTRAP_LOOP_WAIT_S for a background bootstrap. On a loaded
    # CI runner the init overruns that window, the goal write is silently
    # dropped by design, and the continuation path no-ops — the recurring
    # sends == [] flake. Warming here uses the direct construction path, so
    # the loop-thread set() always finds a cached DB.
    goals._get_session_db()
    yield home
    goals._DB_CACHE.clear()


def _make_source() -> SessionSource:
    return SessionSource(
        platform=Platform.TELEGRAM,
        user_id="u1",
        chat_id="c1",
        user_name="tester",
        chat_type="dm",
    )


class _RecordingAdapter:
    """Minimal adapter that records send() invocations."""

    def __init__(self) -> None:
        self._pending_messages: dict = {}
        self.sends: list[dict] = []

    async def send(self, chat_id: str, content: str, reply_to=None, metadata=None):
        self.sends.append({"chat_id": chat_id, "content": content, "metadata": metadata})

        class _R:
            success = True
            message_id = "mock-msg"

        return _R()


def _make_runner_with_adapter(session_id: str | None = None):
    from gateway.run import GatewayRunner
    import uuid

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")},
    )
    runner.adapters = {}
    runner._running_agents = {}

    src = _make_source()
    # Default to a unique session_id so parallel runs
    # don't see each other's GoalManager state (DEFAULT_DB_PATH gets frozen at
    # module-import time, defeating per-test HERMES_HOME monkeypatches).
    session_entry = SessionEntry(
        session_key=build_session_key(src),
        session_id=session_id or f"goal-sess-{uuid.uuid4().hex[:8]}",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )

    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = session_entry
    runner.session_store._generate_session_key.return_value = build_session_key(src)

    adapter = _RecordingAdapter()
    runner.adapters[Platform.TELEGRAM] = adapter
    return runner, adapter, session_entry, src


async def _drain_until(condition, timeout=5.0):
    """Yield to the event loop until ``condition()`` is truthy (bounded).

    The goal-continuation path finishes its sends/enqueues on spawned tasks;
    a fixed 0.05s sleep raced them on loaded CI runners (#88975). Returns as
    soon as the condition holds — the asserts after the call stay exact.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    while not condition() and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh", [False, True])
async def test_only_human_admissions_after_the_blocker_can_answer_it(hermes_home, fresh):
    from gateway.session_authority import LiveSession, SessionAuthority, admission_row
    from gateway.session_contract import SessionRef
    from gateway.session_queue_batch import claim_ready, claimed_goal_reply, compile_claim
    from hermes_cli.goals import manager as goals
    from tests.fixtures.storage_seed import seed_session

    runner, _, entry, src = _make_runner_with_adapter("s")
    store = goals._get_session_db()
    assert store is not None
    seed_session(store, "s", "test")
    epoch = store.runtime.begin_epoch(instance_id="test")
    runner._draining = False
    authority = SessionAuthority(runner, profile_id="owned", instance_id="test", epoch=epoch, persistence=store)
    ref = SessionRef("owned", "s")
    authority.sessions["s"] = live = LiveSession(src, "route")
    mgr = goals.GoalManager("s")
    mgr.set("ship")

    def admit(text, **extra):
        record, _ = store.admissions.admit(epoch=epoch, principal_id="human", session_id="s",
                                           request_id=text, payload={"text": text, **extra})
        return admission_row(record)

    rows = [admit("yes")]
    with mgr.unless_replaced():
        mgr._pause_state(goals.NEEDS_USER_PAUSE_PREFIX + "publish?")
    if fresh:
        rows.extend([admit("approved", local_automation_v1={"identity": "process-exit"}), admit("not yet")])
    batch = rows if fresh else []
    row = await claim_ready(authority, store, ref, live, compile_claim(rows[0], batch), batch)
    assert "yes" in row["payload"]["text"]  # model still gets the entire turn
    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "wait", False, None, False)) as judge:
        await runner._post_turn_goal_continuation(
            session_entry=entry, source=None, final_response="OK",
            user_message=claimed_goal_reply(row))
    assert [call.args[1] for call in judge.call_args_list] == (["User's reply:\nnot yet"] if fresh else [])


@pytest.mark.asyncio
async def test_goal_verdict_continue_enqueues_continuation(hermes_home):
    """When the judge says continue, both the 'continuing' status and the
    continuation-prompt event must be delivered. The continuation prompt is
    routed through the adapter's pending-messages FIFO so the goal loop
    proceeds on the next turn."""
    runner, adapter, session_entry, src = _make_runner_with_adapter()

    from hermes_cli.goals import GoalManager

    mgr = GoalManager(session_entry.session_id)
    mgr.set("polish the docs")

    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "still needs work", False, None, False)):
        await runner._post_turn_goal_continuation(
            session_entry=session_entry,
            source=src,
            final_response="here's a partial edit",
        )
        await _drain_until(lambda: adapter.sends and adapter._pending_messages)

    # Status line sent back
    assert len(adapter.sends) == 1
    assert "Continuing toward goal" in adapter.sends[0]["content"]
    # Continuation prompt enqueued for next turn
    assert adapter._pending_messages, "continuation prompt must be enqueued in pending_messages"


@pytest.mark.asyncio
async def test_goal_verdict_budget_exhausted_sends_pause(hermes_home):
    """When the budget is exhausted, a '⏸ Goal paused' message must be sent
    and no further continuation enqueued."""
    runner, adapter, session_entry, src = _make_runner_with_adapter()

    from hermes_cli.goals import GoalManager, save_goal

    mgr = GoalManager(session_entry.session_id, default_max_turns=2)
    state = mgr.set("tiny goal", max_turns=2)
    state.turns_used = 2
    save_goal(session_entry.session_id, state)

    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "keep going", False, None, False)):
        await runner._post_turn_goal_continuation(
            session_entry=session_entry,
            source=src,
            final_response="still partial",
        )
        await _drain_until(lambda: adapter.sends)

    assert len(adapter.sends) == 1
    content = adapter.sends[0]["content"]
    assert "paused" in content.lower()
    assert "turns used" in content.lower()
    # No continuation enqueued when budget is exhausted
    assert not adapter._pending_messages


@pytest.mark.asyncio
async def test_auto_armed_two_phase_mission_evaluates_turn1_even_when_created_after_turn_received_at(
    hermes_home,
):
    """Turn-1 outbound 2-phase REQUEST auto-arms GoalManager on load with created_at > turn_received_at;
    _post_turn_goal_continuation MUST still evaluate Turn 1 so WAIT barrier parks on corr1,
    while a manually created mid-turn /goal still skips."""
    import time
    from hermes_cli import goals
    from hermes_cli.bridge_correlations import record_open_bridge_correlation
    from hermes_cli.goals import GoalManager
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession

    runner, _adapter, session_entry, src = _make_runner_with_adapter("local-auto-arm-t1")
    runner._goal_max_turns_from_config = lambda: 20

    async def _run_sync(fn, *args):
        return fn(*args)

    runner._run_in_executor_with_context = _run_sync

    async def _noop_async(*_a, **_kw):
        return None

    runner._defer_goal_status_notice_after_delivery = _noop_async

    db = goals._get_session_db()
    assert db is not None
    db.sessions.create(NewSession(session_id=session_entry.session_id, source="cli"))
    db.messages.append(
        session_entry.session_id,
        NewMessage(role="user", content="Run 2-phase mission across bridge"),
    )

    turn_received_at = time.time() - 5.0
    record_open_bridge_correlation(
        session_entry.session_id,
        "corr-auto-t1-001",
        hermes_home=hermes_home,
        scope_tier="OPERATIONAL_TASK",
        mission_phase_index=1,
        mission_phases_total=2,
        summary="Phase 1",
    )

    await runner._post_turn_goal_continuation(
        session_entry=session_entry,
        source=src,
        final_response="Phase 1 sent; awaiting reply.",
        turn_had_tool_calls=True,
        turn_received_at=turn_received_at,
    )

    mgr = GoalManager(session_entry.session_id)
    assert mgr.state is not None
    assert mgr.state.status == "active"
    assert mgr.state.turns_used == 1
    assert mgr.state.waiting_on_bridge_correlation == "corr-auto-t1-001"
    assert mgr.state.last_verdict == "wait"

    # Manual mid-turn /goal (not mission auto-armed) MUST still be skipped when created_at > turn_received_at
    runner2, adapter2, se2, src2 = _make_runner_with_adapter("local-manual-midturn")
    runner2._goal_max_turns_from_config = lambda: 20
    runner2._run_in_executor_with_context = _run_sync
    runner2._defer_goal_status_notice_after_delivery = _noop_async
    old_ts = time.time() - 10.0
    GoalManager(se2.session_id).set("Manual mid-turn goal")
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        side_effect=AssertionError("judge must not evaluate manual mid-turn goal"),
    ):
        await runner2._post_turn_goal_continuation(
            session_entry=se2,
            source=src2,
            final_response="Unrelated turn",
            turn_received_at=old_ts,
        )
    assert not adapter2._pending_messages


