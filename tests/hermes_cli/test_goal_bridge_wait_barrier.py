"""TDD tests for GoalManager pending outbound bridge correlation WAIT barrier."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def isolated_hermes_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))

    from hermes_cli import goals

    goals._DB_CACHE.clear()
    yield home
    goals._DB_CACHE.clear()


def test_notify_antigravity_wire_file_parks_goal_with_zero_judge_calls_until_reply_or_ttl(
    isolated_hermes_home: Path,
) -> None:
    from hermes_cli.bridge_correlations import (
        list_open_bridge_correlations,
        resolve_bridge_correlation_for_sessions,
    )
    from hermes_cli.goals import GoalManager

    sid = "local-ed77c1f9291e0a47001e8225cddefe2746f883fe0dbb459cf7084c097d0f3f84"
    mgr = GoalManager(session_id=sid, default_max_turns=10)
    mgr.set("Implement and review isolated worktree fix")

    # Simulate exact atomic JSON written by notify_antigravity.py upon HTTP 202 REQUEST acceptance
    now = time.time()
    expires_at = now + 900.0
    digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:24]
    corr_file = isolated_hermes_home / "bridge_correlations" / f"{digest}.json"
    corr_file.parent.mkdir(parents=True, exist_ok=True)
    corr_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "session_id": sid,
                "updated_at": now,
                "correlations": {
                    "corr-agy-review-r1": {
                        "correlation_id": "corr-agy-review-r1",
                        "session_id": sid,
                        "target_node": "agent4070",
                        "target_session": "65d5ed0c-ec61-4285-9f31-b8b2d6f43133",
                        "summary": "Run pytest + Axis 0/1/2 review",
                        "safety_mode": "worktree_auto_iterate",
                        "workflow_round": 1,
                        "max_rounds": 3,
                        "scope_tier": "BUGFIX_TRACK_B",
                        "opened_at": now,
                        "ttl_seconds": 900,
                        "expires_at": expires_at,
                        "status": "open",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    assert len(list_open_bridge_correlations(sid, hermes_home=isolated_hermes_home)) == 1

    # Turn 1 completes right after notify_antigravity.py exited 0: GoalManager MUST park in WAIT
    # with ZERO judge LLM calls and should_continue=False (no [Continuing toward your standing goal] spam).
    with patch("agent.auxiliary_client.call_llm", side_effect=AssertionError("judge must not run while bridge REQUEST is open")):
        d1 = mgr.evaluate_after_turn("Dispatched review REQUEST corr-agy-review-r1 to Antigravity (:8742).")
        assert d1["status"] == "active"
        assert d1["should_continue"] is False
        assert d1["verdict"] == "wait"
        assert d1["continuation_prompt"] is None
        assert "corr-agy-review-r1" in d1["message"]
        assert mgr.state is not None
        assert mgr.state.waiting_on_bridge_correlation == "corr-agy-review-r1"
        assert mgr.is_waiting() is True
        turns_after_park = mgr.state.turns_used

        # Any stray evaluation while still waiting burns 0 turns and makes 0 judge calls
        d_parked = mgr.evaluate_after_turn("Still waiting.")
        assert d_parked["should_continue"] is False
        assert d_parked["verdict"] == "waiting"
        assert mgr.state.turns_used == turns_after_park

    # Desktop control snapshot exposes type="bridge" wait_barrier
    from tui_gateway.methods_session_control import _extract_wait_barrier

    barrier = _extract_wait_barrier(mgr.state)
    assert barrier is not None
    assert barrier["type"] == "bridge"
    assert barrier["target"] == "corr-agy-review-r1"

    # Inbound REPLY admitted on /api/sessions/{id}/handoff resolves corr-agy-review-r1 and unparks GoalManager
    closed = resolve_bridge_correlation_for_sessions(
        [sid], "corr-agy-review-r1", hermes_home=isolated_hermes_home, resolution="admitted_reply"
    )
    assert closed is True
    released = mgr.release_bridge_correlation("corr-agy-review-r1")
    assert released is True
    assert mgr.is_waiting() is False
    assert mgr.state.waiting_on_bridge_correlation is None

    # Now after the REPLY turn runs and verifies completion, judge runs normally and marks goal DONE
    with patch(
        "agent.auxiliary_client.call_llm",
        return_value=MagicMock(
            choices=[MagicMock(message=MagicMock(content='{"verdict": "done", "reason": "review approved and verified"}'))]
        ),
    ):
        d_done = mgr.evaluate_after_turn("Peer review APPROVED; all tests pass.")
    assert d_done["status"] == "done"
    assert d_done["verdict"] == "done"


def test_bridge_wait_barrier_ttl_expiry_unwait_and_session_migration(
    isolated_hermes_home: Path,
) -> None:
    from hermes_cli.bridge_correlations import (
        list_open_bridge_correlations,
        record_open_bridge_correlation,
    )
    from hermes_cli.goals import GoalManager, migrate_goal_to_session

    sid_old = "local-parent-sid"
    sid_new = "local-compacted-child-sid"
    mgr = GoalManager(session_id=sid_old, default_max_turns=10)
    mgr.set("Complete cross-agent TDD loop")

    now = time.time()
    record_open_bridge_correlation(
        sid_old,
        "corr-ttl-1",
        hermes_home=isolated_hermes_home,
        target_node="agent4070",
        summary="Check TTL expiry",
        ttl_seconds=60,
        now=now - 50.0,  # 10s left
    )
    d_wait = mgr.evaluate_after_turn("Sent corr-ttl-1.")
    assert d_wait["verdict"] == "wait"
    assert mgr.is_waiting() is True

    # Context compression migrates both GoalState and open bridge correlations to sid_new
    assert migrate_goal_to_session(sid_old, sid_new, reason="compression") is True
    mgr_new = GoalManager(session_id=sid_new)
    assert mgr_new.state is not None
    assert mgr_new.state.waiting_on_bridge_correlation == "corr-ttl-1"
    assert len(list_open_bridge_correlations(sid_new, hermes_home=isolated_hermes_home)) == 1

    # Simulate TTL expiry by backdating waiting_until & record expires_at
    record_open_bridge_correlation(
        sid_new,
        "corr-ttl-1",
        hermes_home=isolated_hermes_home,
        target_node="agent4070",
        summary="Expired correlation",
        ttl_seconds=30,
        now=now - 120.0,
    )
    mgr_new.state.waiting_until = now - 90.0
    mgr_new._save()

    # is_waiting() lazily clears expired bridge barrier so session is never wedged forever
    assert mgr_new.is_waiting() is False
    assert mgr_new.state.waiting_on_bridge_correlation is None

    # Manual /goal unwait (stop_waiting) also dismisses open correlations on disk so next turn does not re-park
    record_open_bridge_correlation(
        sid_new,
        "corr-manual-unwait",
        hermes_home=isolated_hermes_home,
        target_node="asus-vb",
        summary="Manual unwait test",
        ttl_seconds=900,
        now=now,
    )
    assert mgr_new.evaluate_after_turn("Sent corr-manual-unwait.")["verdict"] == "wait"
    assert mgr_new.stop_waiting() is True
    assert list_open_bridge_correlations(sid_new, hermes_home=isolated_hermes_home) == []

    # GatewayGoalManager.is_waiting delegates when waiting_on_bridge_correlation is set
    from hermes_cli.gateway_automation import GatewayGoalManager

    remote_mgr = GatewayGoalManager.__new__(GatewayGoalManager)
    remote_mgr._state = SimpleNamespace(
        waiting_on_pid=None,
        waiting_on_session=None,
        waiting_until=0.0,
        waiting_on_bridge_correlation="corr-remote-1",
    )
    rpc_calls: list[str] = []
    remote_mgr._rpc = lambda method, *a, **kw: (rpc_calls.append(method) or True)  # type: ignore[method-assign]
    assert remote_mgr.is_waiting() is True
    assert rpc_calls == ["is_waiting"]


@pytest.mark.asyncio
async def test_gateway_expired_bridge_parked_goal_sweep_wakes_idle_session(
    isolated_hermes_home: Path,
) -> None:
    import asyncio
    from gateway.config import Platform
    from gateway.run_goals import GatewayGoalsMixin
    from hermes_cli.bridge_correlations import record_open_bridge_correlation
    from hermes_cli.goals import GoalManager, list_active_bridge_parked_goals

    sid = "sess-idle-expired-bridge"
    mgr = GoalManager(session_id=sid, default_max_turns=8)
    mgr.set("Finish cross-agent verification")
    now = time.time()
    record_open_bridge_correlation(
        sid,
        "corr-crashed-peer",
        hermes_home=isolated_hermes_home,
        target_node="agent4070",
        summary="Long pytest run",
        ttl_seconds=60,
        now=now - 10.0,
    )
    assert mgr.evaluate_after_turn("Waiting on corr-crashed-peer.")["verdict"] == "wait"
    assert len(list_active_bridge_parked_goals()) == 1

    # Backdate deadline past TTL to simulate peer crash
    record_open_bridge_correlation(
        sid,
        "corr-crashed-peer",
        hermes_home=isolated_hermes_home,
        target_node="agent4070",
        summary="Long pytest run",
        ttl_seconds=30,
        now=now - 120.0,
    )
    mgr.state.waiting_until = now - 60.0  # type: ignore[union-attr]
    mgr._save()

    enqueued: list[tuple[str, str]] = []
    fake_source = SimpleNamespace(platform=Platform.TELEGRAM, chat_id="chat-1", thread_id=None, message_id=None)

    class _DummyRunner(GatewayGoalsMixin):
        def __init__(self) -> None:
            self.config = {}
            self._running_agents: dict[str, Any] = {}
            self.session_authority = None

        async def _run_in_executor_with_context(self, fn, *args):
            return await asyncio.to_thread(fn, *args)

        def _orphaned_loop_source(self, target_sid: str, profile=None):
            return fake_source, f"tg:{target_sid}"

        def _delivery_adapter_for(self, source):
            return SimpleNamespace(_active_sessions=set())

        def _enqueue_fifo(self, key: str, event: Any, adapter: Any) -> None:
            enqueued.append((key, event.text))

    runner = _DummyRunner()
    woke = await runner._expire_bridge_parked_goal_one(sid, mgr.state, now, None)
    assert woke is True
    assert len(enqueued) == 1
    assert "corr-crashed-peer" in enqueued[0][1]
    assert "Finish cross-agent verification" in enqueued[0][1]
    assert GoalManager(session_id=sid).is_waiting() is False


@pytest.mark.asyncio
async def test_interleaved_turn_parking_on_bridge_withdraws_stale_queued_continuations(
    isolated_hermes_home: Path,
) -> None:
    import asyncio
    import json
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.run_busy import GatewayBusySessionMixin
    from gateway.run_goals import GatewayGoalsMixin
    from hermes_cli.bridge_correlations import (
        record_open_bridge_correlation,
        resolve_bridge_correlation_for_sessions,
    )
    from hermes_cli.goals import GoalManager

    sid = "local-interleaved-e2e"
    route = f"agent:main:local:dm:{sid}"
    mgr = GoalManager(session_id=sid, default_max_turns=10)
    mgr.set("Two-round bridge auto-iterate")

    now = time.time()
    record_open_bridge_correlation(
        sid,
        "corr-round-2",
        hermes_home=isolated_hermes_home,
        target_node="agent4070",
        target_session="5aa3b70a-07e8-47f0-9740-eee2b3d9a1c8",
        summary="Round 2 review",
        ttl_seconds=900,
        now=now,
    )
    assert mgr.evaluate_after_turn("Dispatched Round 2.")["verdict"] == "wait"

    # 1. _goal_still_active_for_session must return False while parked in WAIT, without deactivating the goal
    class _BusyProbe(GatewayBusySessionMixin):
        pass

    busy_probe = _BusyProbe()
    assert GoalManager(session_id=sid).is_active() is True
    assert busy_probe._goal_still_active_for_session(sid) is False

    # Closing the correlation restores _goal_still_active_for_session -> True
    assert (
        resolve_bridge_correlation_for_sessions(
            [sid],
            "corr-round-2",
            hermes_home=isolated_hermes_home,
            resolution="admitted_reply",
        )
        is True
    )
    assert busy_probe._goal_still_active_for_session(sid) is True

    # Re-open fresh Round 2 correlation to test _post_turn_goal_continuation queue withdrawal
    record_open_bridge_correlation(
        sid,
        "corr-round-2b",
        hermes_home=isolated_hermes_home,
        target_node="agent4070",
        target_session="5aa3b70a-07e8-47f0-9740-eee2b3d9a1c8",
        summary="Round 2b review",
        ttl_seconds=900,
        now=now + 10.0,
    )

    local_source = SimpleNamespace(
        platform=Platform.LOCAL,
        chat_id=sid,
        thread_id=None,
        message_id=None,
        user_id="local",
    )
    stale_cont = MessageEvent(
        text="[Continuing toward your standing goal]\nGoal: Two-round bridge auto-iterate",
        message_type=MessageType.TEXT,
        source=local_source,
    )
    real_user_msg = MessageEvent(
        text="Real queued user instruction",
        message_type=MessageType.TEXT,
        source=local_source,
    )
    adapter = SimpleNamespace(_pending_messages={route: stale_cont})

    rows = [
        SimpleNamespace(
            admission_id="adm-goal-stale",
            status="queued",
            principal_id=f"automation:{route}",
            target_session_id=sid,
            request_id=json.dumps(["goal-continuation", route, "u-stale"], separators=(",", ":")),
        ),
        SimpleNamespace(
            admission_id="adm-completion-keep",
            status="queued",
            principal_id=f"automation:{route}",
            target_session_id=sid,
            request_id=json.dumps(["completion", "proc-1", "u-comp"], separators=(",", ":")),
        ),
        SimpleNamespace(
            admission_id="adm-bridge-keep",
            status="queued",
            principal_id="api:handoff",
            target_session_id=sid,
            request_id="bridge-reply-idem-1",
        ),
    ]
    cancelled_ids: list[str] = []

    class _FakeAdmissions:
        def list(self, *, session_id: str, pending_only: bool = True):
            assert session_id == sid
            return list(rows)

    class _FakeAuthority:
        profile_id = "default"
        persistence = SimpleNamespace(admissions=_FakeAdmissions())
        sessions = {sid: SimpleNamespace(route=route, source=local_source)}

        async def cancel_queued(self, actor: Any, ref: Any, admission_id: str):
            cancelled_ids.append(admission_id)
            return SimpleNamespace(outcome="cancelled")

    entry = SimpleNamespace(
        session_id=sid,
        session_key=route,
        origin=local_source,
    )

    class _GoalHookRunner(GatewayGoalsMixin, GatewayBusySessionMixin):
        def __init__(self) -> None:
            self.config = {}
            self.session_authority = _FakeAuthority()
            self.session_authority.runner = self  # type: ignore[attr-defined]
            self.session_store = SimpleNamespace(
                entries={route: entry},
                get_entry=lambda k: entry if k == route else None,
                lookup_by_session_key=lambda k: entry if k == route else None,
            )
            self._overflow_events = [stale_cont, real_user_msg]

        def _overflow_queue(self, session_key: str):
            return list(self._overflow_events) if session_key == route else []

        def _peek_session_state(self, session_key: str):
            outer = self

            class _Conv:
                @property
                def queued_events(self):
                    return outer._overflow_events

                @queued_events.setter
                def queued_events(self, val):
                    outer._overflow_events = list(val)

            return SimpleNamespace(conversation=_Conv())

        async def _warm_goals_session_db(self, label: str) -> None:
            return None

        async def _post_turn_manager(self, session_entry: Any, label: str, attr: str, loader: Any):
            factory = loader()
            return factory(session_entry.session_id)

        def _goal_max_turns_from_config(self) -> int:
            return 10

        async def _run_in_executor_with_context(self, fn, *args):
            return await asyncio.to_thread(fn, *args)

        async def _defer_goal_status_notice_after_delivery(self, source: Any, msg: str, run_generation=None):
            return None

        def _delivery_adapter_for(self, source: Any):
            return adapter

        def _session_key_for_source(self, source: Any) -> str:
            return route

    runner = _GoalHookRunner()
    await runner._post_turn_goal_continuation(
        session_entry=entry,
        source=local_source,
        final_response="Dispatched corr-round-2b and waiting for peer REPLY.",
    )

    assert GoalManager(session_id=sid).is_waiting() is True
    assert route not in adapter._pending_messages
    assert runner._overflow_events == [real_user_msg]
    assert cancelled_ids == ["adm-goal-stale"]

