"""TDD regression suite for standing-goal loop resilience and bridge wait-barrier contracts.

Covers:
1. Judge feedback injection in standing-goal continuation prompts (Slice A1).
2. N=3 stagnation circuit-breaker across GoalManager and all turn surfaces (Slice A2).
3. Fallback error/interruption notice skip guards across surfaces and choke points (Slice B).
4. Discriminated WaitBarrierBridge wire contract validation (Slice C1).
"""

from __future__ import annotations

import json
import queue
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionEntry, SessionSource, build_session_key


@pytest.fixture
def isolated_hermes_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HERMES_HOME + Path.home() with pre-warmed SessionDB cache."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))

    from hermes_cli import goals

    goals._DB_CACHE.clear()
    goals._get_session_db()
    yield home
    goals._DB_CACHE.clear()


class _RecordingAdapter:
    """Minimal messaging adapter recording send() calls and queued FIFO events."""

    def __init__(self) -> None:
        self._pending_messages: dict = {}
        self.sends: list[dict] = []

    async def send(self, chat_id: str, content: str, reply_to=None, metadata=None):
        self.sends.append({"chat_id": chat_id, "content": content, "metadata": metadata})
        return SimpleNamespace(success=True, message_id="msg-1")


def _make_gateway_runner(session_id: str):
    """Construct a bare GatewayRunner with a Telegram source + SessionEntry for post-turn hooks."""
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")},
    )
    runner.adapters = {}
    runner._running_agents = {}

    source = SessionSource(
        platform=Platform.TELEGRAM,
        user_id="u1",
        chat_id="c1",
        user_name="tester",
        chat_type="dm",
    )
    session_key = build_session_key(source)
    entry = SessionEntry(
        session_key=session_key,
        session_id=session_id,
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )

    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = entry
    runner.session_store._generate_session_key.return_value = session_key

    adapter = _RecordingAdapter()
    runner.adapters[Platform.TELEGRAM] = adapter
    return runner, adapter, entry, source


# ──────────────────────────────────────────────────────────────────────
# Slice A1 — Judge feedback injection (-k judge_feedback)
# ──────────────────────────────────────────────────────────────────────


class TestJudgeFeedback:
    def test_judge_feedback_injected_across_plain_contract_and_subgoal_prompts(
        self, isolated_hermes_home: Path
    ) -> None:
        from gateway.run import GatewayRunner
        from hermes_cli.goals import GoalContract, GoalManager

        reason = "Unit tests for edge-case auth expiry were not executed yet."

        # 1. Plain goal
        mgr_plain = GoalManager(session_id="jf-plain")
        mgr_plain.set("Ship token refresh flow")
        with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", reason, False, None, False)):
            d_plain = mgr_plain.evaluate_after_turn("Implemented refresh endpoint.")
        p_plain = d_plain["continuation_prompt"]
        assert p_plain is not None
        assert p_plain.startswith("[Continuing toward your standing goal]\nGoal: Ship token refresh flow\n\n")
        assert GatewayRunner._is_goal_continuation_event(SimpleNamespace(text=p_plain)) is True
        assert (
            "Judge feedback on your last turn (why the goal is not yet complete):\n"
            f"{reason}\n\n"
            "Continue working toward this goal."
        ) in p_plain

        # 2. Subgoal variant
        mgr_sub = GoalManager(session_id="jf-sub")
        mgr_sub.set("Ship token refresh flow")
        mgr_sub.add_subgoal("Verify revocation audit log")
        with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", reason, False, None, False)):
            d_sub = mgr_sub.evaluate_after_turn("Updated revocation logic.")
        p_sub = d_sub["continuation_prompt"]
        assert p_sub is not None
        assert p_sub.startswith("[Continuing toward your standing goal]\nGoal: Ship token refresh flow\n\n")
        assert GatewayRunner._is_goal_continuation_event(p_sub) is True
        assert (
            "Judge feedback on your last turn (why the goal is not yet complete):\n"
            f"{reason}\n\n"
            "Goal checklist (✓ previously reported, ○ outstanding; recheck if contradicted):\n"
        ) in p_sub

        # 3. Completion-contract variant (with subgoals folded in)
        mgr_con = GoalManager(session_id="jf-contract")
        mgr_con.set(
            "Ship token refresh flow",
            contract=GoalContract(outcome="Refresh endpoint works", verification="pytest tests/test_auth.py"),
        )
        mgr_con.add_subgoal("Zero lint warnings")
        with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", reason, False, None, False)):
            d_con = mgr_con.evaluate_after_turn("Edited auth handler.")
        p_con = d_con["continuation_prompt"]
        assert p_con is not None
        assert p_con.startswith("[Continuing toward your standing goal]\nGoal: Ship token refresh flow\n\n")
        assert GatewayRunner._is_goal_continuation_event(p_con) is True
        assert (
            "Judge feedback on your last turn (why the goal is not yet complete):\n"
            f"{reason}\n\n"
            "Completion contract:\n"
        ) in p_con

    def test_judge_feedback_template_constants_remain_direct_format_compatible(self) -> None:
        from hermes_cli.goals import (
            CONTINUATION_PROMPT_TEMPLATE,
            CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE,
            CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE,
        )

        plain = CONTINUATION_PROMPT_TEMPLATE.format(goal="ship feature")
        with_contract = CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE.format(
            goal="ship feature", contract_block="Outcome: green CI"
        )
        with_subgoals = CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE.format(
            goal="ship feature", subgoals_block="- 1. add docs"
        )
        for rendered in (plain, with_contract, with_subgoals):
            assert rendered.startswith("[Continuing toward your standing goal]\nGoal: ship feature\n\n")
            assert "Judge feedback on your last turn" not in rendered

    def test_judge_feedback_whitespace_normalization_and_500_char_truncation(
        self, isolated_hermes_home: Path
    ) -> None:
        from hermes_cli.goals import _JUDGE_FEEDBACK_MAX_CHARS, GoalManager

        assert _JUDGE_FEEDBACK_MAX_CHARS == 500
        mgr = GoalManager(session_id="jf-trunc")
        mgr.set("Harden parser")
        noisy_reason = "First   line\n\n\tSecond   line   " + ("word " * 140)
        with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", noisy_reason, False, None, False)):
            decision = mgr.evaluate_after_turn("Drafted parser.")
        prompt = decision["continuation_prompt"]
        assert prompt is not None
        assert prompt.startswith("[Continuing toward your standing goal]\nGoal: Harden parser\n\n")
        assert "First line Second line " in prompt
        assert "… [truncated]\n\nContinue working toward this goal." in prompt
        assert "\t" not in prompt

    def test_judge_feedback_omitted_on_parse_failure_transport_failure_and_zero_arg_calls(
        self, isolated_hermes_home: Path
    ) -> None:
        from hermes_cli.goals import GoalManager

        mgr = GoalManager(session_id="jf-omit")
        mgr.set("Fix flaky test")

        # Parse failure must NOT leak internal parse-error diagnostics as judge feedback
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("continue", "judge reply was not JSON: 'oops'", True, None, False),
        ):
            d_parse = mgr.evaluate_after_turn("Ran initial repro.")
        assert d_parse["continuation_prompt"] is not None
        assert "Judge feedback on your last turn" not in d_parse["continuation_prompt"]

        # Transport failure must NOT inject transport error text as judge feedback
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("continue", "judge error: TimeoutError", False, None, True),
        ):
            d_tx = mgr.evaluate_after_turn("Checked logs.")
        assert d_tx["continuation_prompt"] is not None
        assert "Judge feedback on your last turn" not in d_tx["continuation_prompt"]

        # Zero-arg calls (resume, barrier lift, compression recovery) and blank feedback omit block
        assert "Judge feedback on your last turn" not in (mgr.next_continuation_prompt() or "")
        assert "Judge feedback on your last turn" not in (
            mgr.next_continuation_prompt(judge_feedback="   \n\t  ") or ""
        )


# ──────────────────────────────────────────────────────────────────────
# Slice A2 — Stagnation circuit-breaker (-k stagnation)
# ──────────────────────────────────────────────────────────────────────


class TestStagnationCircuitBreaker:
    def test_stagnation_pauses_after_three_zero_tool_continue_turns_and_resets_on_progress(
        self, isolated_hermes_home: Path
    ) -> None:
        from hermes_cli.goals import DEFAULT_MAX_CONSECUTIVE_STAGNANT_TURNS, GoalManager

        assert DEFAULT_MAX_CONSECUTIVE_STAGNANT_TURNS == 3
        mgr = GoalManager(session_id="stag-zero-tools", default_max_turns=20)
        mgr.set("Implement migration script")

        replies = [
            "I will inspect the database migration directory next to plan the schema update.",
            "Next I should review the Alembic revision graph before writing any new migration files.",
            "Let me first outline the column constraints required by the user profile table.",
        ]
        reasons = [
            "No migration file created yet",
            "Alembic revision still missing",
            "Schema update not applied",
        ]

        with patch("hermes_cli.goals.manager.judge_goal", side_effect=[(
            "continue", reasons[i], False, None, False
        ) for i in range(3)]):
            d1 = mgr.evaluate_after_turn(replies[0], turn_had_tool_calls=False)
            assert d1["should_continue"] is True
            assert mgr.state is not None and mgr.state.consecutive_stagnant_turns == 1

            d2 = mgr.evaluate_after_turn(replies[1], turn_had_tool_calls=False)
            assert d2["should_continue"] is True
            assert mgr.state.consecutive_stagnant_turns == 2

            d3 = mgr.evaluate_after_turn(replies[2], turn_had_tool_calls=False)
            assert d3["status"] == "paused"
            assert d3["should_continue"] is False
            assert d3["continuation_prompt"] is None
            assert mgr.state.status == "paused"
            assert "no observable progress for 3 consecutive turns" in (mgr.state.paused_reason or "")
            assert "no tool activity" in (mgr.state.paused_reason or "")
            assert "/goal resume" in d3["message"]
            assert "/goal clear" in d3["message"]

        # Verify tool activity + distinct reply + distinct judge reason resets counter from 2 -> 0
        mgr_reset = GoalManager(session_id="stag-reset-progress", default_max_turns=20)
        mgr_reset.set("Implement migration script")
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            side_effect=[
                ("continue", "Reason alpha one", False, None, False),
                ("continue", "Reason beta two", False, None, False),
                ("continue", "Reason gamma three", False, None, False),
            ],
        ):
            mgr_reset.evaluate_after_turn(replies[0], turn_had_tool_calls=False)
            mgr_reset.evaluate_after_turn(replies[1], turn_had_tool_calls=False)
            assert mgr_reset.state is not None and mgr_reset.state.consecutive_stagnant_turns == 2

            d_prog = mgr_reset.evaluate_after_turn(
                "Created alembic/versions/0042_add_profile_index.py and verified upgrade head passed.",
                turn_had_tool_calls=True,
            )
            assert d_prog["should_continue"] is True
            assert mgr_reset.state.consecutive_stagnant_turns == 0

    def test_stagnation_exact_and_near_duplicate_replies_pause_without_persisting_raw_text(
        self, isolated_hermes_home: Path
    ) -> None:
        from hermes_cli.goals import GoalManager

        sentinel = "SENSITIVE_INLINE_TOKEN_99481"
        near_dup_replies = [
            f"Attempt 1: Checked the deployment manifest with {sentinel}, waiting on database migration lock.",
            f"Attempt 2: Checked the deployment manifest with {sentinel}; waiting on database migration lock!",
            f"Attempt 3 - Checked the deployment manifest with {sentinel}, waiting on database migration lock...",
            f"Attempt 4: Checked the deployment manifest with {sentinel} — waiting on database migration lock.",
        ]
        distinct_reasons = [
            "Manifest still locked on turn one",
            "Database migration lock still present on turn two",
            "Deployment verification command has not completed",
            "Service health probe not yet executed",
        ]

        mgr = GoalManager(session_id="stag-near-dup", default_max_turns=20)
        mgr.set("Roll out staging manifest")
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            side_effect=[("continue", r, False, None, False) for r in distinct_reasons],
        ):
            # Turn 1 establishes baseline fingerprint (tool call happened, no prior reply)
            d1 = mgr.evaluate_after_turn(near_dup_replies[0], turn_had_tool_calls=True)
            assert d1["should_continue"] is True
            assert mgr.state is not None and mgr.state.consecutive_stagnant_turns == 0

            # Turns 2..4 are near-duplicates despite counter & punctuation drift
            d2 = mgr.evaluate_after_turn(near_dup_replies[1], turn_had_tool_calls=True)
            assert d2["should_continue"] is True
            assert mgr.state.consecutive_stagnant_turns == 1

            d3 = mgr.evaluate_after_turn(near_dup_replies[2], turn_had_tool_calls=True)
            assert d3["should_continue"] is True
            assert mgr.state.consecutive_stagnant_turns == 2

            d4 = mgr.evaluate_after_turn(near_dup_replies[3], turn_had_tool_calls=True)
            assert d4["status"] == "paused"
            assert d4["should_continue"] is False
            assert "repeated/near-duplicate reply" in (mgr.state.paused_reason or "")

        # Privacy check: raw assistant text must NEVER appear in serialized GoalState JSON
        raw_json = mgr.state.to_json()
        assert sentinel not in raw_json
        assert "deployment manifest" not in raw_json.lower()
        assert mgr.state.last_response_hash is not None
        assert re.fullmatch(r"[0-9a-f]{16}", mgr.state.last_response_hash)
        assert 3 <= len(mgr.state.last_response_fingerprint) <= 64
        assert all(re.fullmatch(r"[0-9a-f]{8}", h) for h in mgr.state.last_response_fingerprint)

        # Short 1-2 word synthetic test replies ("step 1", "step 2", ...) with omitted tool signal must NOT collide
        mgr_short = GoalManager(session_id="stag-short-synthetic", default_max_turns=20)
        mgr_short.set("Synthetic multi-turn test")
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            side_effect=[("continue", f"distinct reason {i}", False, None, False) for i in range(5)],
        ):
            for idx in range(1, 6):
                dec = mgr_short.evaluate_after_turn(f"step {idx}")
                assert dec["should_continue"] is True
                assert mgr_short.state is not None and mgr_short.state.consecutive_stagnant_turns == 0

    def test_stagnation_repeated_identical_judge_reason_pauses(
        self, isolated_hermes_home: Path
    ) -> None:
        from hermes_cli.goals import GoalManager

        mgr = GoalManager(session_id="stag-same-reason", default_max_turns=20)
        mgr.set("Complete end-to-end integration proof")

        distinct_replies = [
            "Refactored the request router module and updated the import table cleanly.",
            "Executed static type analysis across client packages and resolved union narrowing.",
            "Inspected telemetry counters in local metrics harness and formatted summary output.",
            "Updated developer documentation notes for the local CLI subcommand options.",
        ]
        repeated_reasons = [
            "Integration test tests/test_e2e.py was still never executed",
            "  integration test   tests/test_e2e.py was still NEVER executed\n",
            "Integration test tests/test_e2e.py was still never executed",
            "INTEGRATION TEST tests/test_e2e.py was still never executed",
        ]

        with patch(
            "hermes_cli.goals.manager.judge_goal",
            side_effect=[("continue", r, False, None, False) for r in repeated_reasons],
        ):
            d1 = mgr.evaluate_after_turn(distinct_replies[0], turn_had_tool_calls=True)
            assert d1["should_continue"] is True
            assert mgr.state is not None and mgr.state.consecutive_stagnant_turns == 0

            d2 = mgr.evaluate_after_turn(distinct_replies[1], turn_had_tool_calls=True)
            assert d2["should_continue"] is True
            assert mgr.state.consecutive_stagnant_turns == 1

            d3 = mgr.evaluate_after_turn(distinct_replies[2], turn_had_tool_calls=True)
            assert d3["should_continue"] is True
            assert mgr.state.consecutive_stagnant_turns == 2

            d4 = mgr.evaluate_after_turn(distinct_replies[3], turn_had_tool_calls=True)
            assert d4["status"] == "paused"
            assert d4["should_continue"] is False
            assert "repeated judge reason" in (mgr.state.paused_reason or "")
            assert mgr.state.last_reason_hash is not None
            assert re.fullmatch(r"[0-9a-f]{16}", mgr.state.last_reason_hash)

    def test_stagnation_unobservable_wait_fallthrough_does_not_reset_while_confirmed_parks_and_controls_reset(
        self, isolated_hermes_home: Path
    ) -> None:
        from hermes_cli.goals import GoalContract, GoalManager, GoalState

        # Legacy JSON row omitting stagnation keys deserializes cleanly
        legacy = GoalState.from_json('{"goal": "legacy goal", "status": "active", "turns_used": 3}')
        assert legacy.consecutive_stagnant_turns == 0
        assert legacy.last_response_hash is None
        assert legacy.last_response_fingerprint == []
        assert legacy.last_reason_hash is None

        # Parse & transport failures do NOT increment stagnation, and unobservable wait PID fall-through does NOT reset
        mgr = GoalManager(session_id="stag-wait-fallthrough", default_max_turns=20)
        mgr.set("Deploy background worker")
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            side_effect=[
                ("continue", "Reason 1", False, None, False),
                ("continue", "judge reply was not JSON", True, None, False),
                ("continue", "judge error: RuntimeError", False, None, True),
                ("continue", "Reason 2", False, None, False),
                ("wait", "Waiting on dead remote pid", False, {"pid": 999999}, False),
            ],
        ), patch("hermes_cli.goals.manager._pid_alive", return_value=False):
            mgr.evaluate_after_turn("First planning note without tools.", turn_had_tool_calls=False)
            assert mgr.state is not None and mgr.state.consecutive_stagnant_turns == 1

            # Parse failure + transport failure leave stagnation counter untouched at 1
            mgr.evaluate_after_turn("Second note during judge parse glitch.", turn_had_tool_calls=False)
            assert mgr.state.consecutive_stagnant_turns == 1
            mgr.evaluate_after_turn("Third note during judge transport glitch.", turn_had_tool_calls=False)
            assert mgr.state.consecutive_stagnant_turns == 1

            # Valid continue increments to 2
            mgr.evaluate_after_turn("Fourth planning note still without tools.", turn_had_tool_calls=False)
            assert mgr.state.consecutive_stagnant_turns == 2

            # Judge asks to wait on dead PID -> _apply_wait_directive returns None -> falls through to continue
            # MUST NOT reset stagnation; increments to 3 and auto-pauses!
            d_fallthrough = mgr.evaluate_after_turn(
                "Fifth note claiming background PID 999999 is running.", turn_had_tool_calls=False
            )
            assert d_fallthrough["status"] == "paused"
            assert d_fallthrough["should_continue"] is False
            assert mgr.state.consecutive_stagnant_turns == 3

        # User control mutations and human prompt authorization reset stagnation state completely
        def _assert_clean_stagnation(st: GoalState) -> None:
            assert st.consecutive_stagnant_turns == 0
            assert st.last_response_hash is None
            assert st.last_response_fingerprint == []
            assert st.last_reason_hash is None

        mgr.resume()
        assert mgr.state is not None
        _assert_clean_stagnation(mgr.state)

        def _seed_dirty(m: GoalManager) -> None:
            assert m.state is not None
            m.state.consecutive_stagnant_turns = 2
            m.state.last_response_hash = "0123456789abcdef"
            m.state.last_response_fingerprint = ["deadbeef", "cafebabe", "12345678"]
            m.state.last_reason_hash = "fedcba9876543210"

        _seed_dirty(mgr)
        mgr.add_subgoal("Include rollback test")
        _assert_clean_stagnation(mgr.state)

        _seed_dirty(mgr)
        mgr.add_gate("pytest -q")
        _assert_clean_stagnation(mgr.state)
        mgr.clear_gates()

        _seed_dirty(mgr)
        mgr.set_contract(GoalContract(outcome="Worker healthy"))
        _assert_clean_stagnation(mgr.state)

        _seed_dirty(mgr)
        mgr.authorize_new_user_prompt("Try checking the supervisor socket instead")
        _assert_clean_stagnation(mgr.state)

        # Confirmed judge `wait` park resets stagnation
        _seed_dirty(mgr)
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("wait", "Waiting 30s for worker boot", False, {"seconds": 30}, False),
        ):
            d_wait = mgr.evaluate_after_turn("Spawned worker; waiting 30s.", turn_had_tool_calls=True)
        assert d_wait["verdict"] == "wait"
        _assert_clean_stagnation(mgr.state)
        mgr.stop_waiting()

        # `done` verdict resets stagnation
        _seed_dirty(mgr)
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("done", "All checks green", False, None, False),
        ):
            d_done = mgr.evaluate_after_turn("Worker verified healthy.", turn_had_tool_calls=True)
        assert d_done["status"] == "done"
        _assert_clean_stagnation(mgr.state)

    @pytest.mark.asyncio
    async def test_stagnation_turn_messages_have_tool_activity_and_gateway_non_owner_resolution(
        self, isolated_hermes_home: Path
    ) -> None:
        from gateway.run import GatewayRunner
        from gateway.session_results import execution_result
        from gateway.session_viewer_automation import invoke
        from hermes_cli.gateway_automation import GatewayGoalManager
        from hermes_cli.goals import turn_messages_have_tool_activity

        assert turn_messages_have_tool_activity(None) is None
        assert turn_messages_have_tool_activity([]) is None

        # Prior turn had tool calls before history_offset=3; current turn has none -> False
        history_with_prior_tools = [
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1"}]},
            {"role": "tool", "tool_call_id": "tc1", "content": "ok"},
            {"role": "user", "content": "turn 2"},
            {"role": "assistant", "content": "pure prose with zero tools"},
        ]
        assert turn_messages_have_tool_activity(history_with_prior_tools, history_offset=3) is False

        # Mid-turn context compression shrank messages below history_offset=10 -> falls back to last user row
        compressed_with_tool = [
            {"role": "system", "content": "compressed summary"},
            {"role": "user", "content": "continue goal"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "tc2"}]},
            {"role": "tool", "tool_call_id": "tc2", "content": "done"},
            {"role": "assistant", "content": "ran tool after compression"},
        ]
        assert turn_messages_have_tool_activity(compressed_with_tool, history_offset=10) is True

        compressed_without_tool = [
            {"role": "system", "content": "compressed summary"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "old"}]},
            {"role": "tool", "tool_call_id": "old", "content": "old"},
            {"role": "user", "content": "continue goal"},
            {"role": "assistant", "content": "no tool after last user prompt"},
        ]
        assert turn_messages_have_tool_activity(compressed_without_tool, history_offset=10) is False

        # Gateway 3-tier _turn_had_tool_calls resolution when execution_result.get() is None (non-owner adapter)
        assert execution_result.get() is None
        assert (
            GatewayRunner._turn_had_tool_calls(
                agent_result={"messages": compressed_with_tool, "history_offset": 10},
                event=None,
            )
            is True
        )
        # Streamed already_sent turn returns agent_result=None; event._goal_turn_had_tool_calls carries signal
        streamed_event_false = SimpleNamespace(_goal_turn_had_tool_calls=False)
        streamed_event_true = SimpleNamespace(_goal_turn_had_tool_calls=True)
        assert GatewayRunner._turn_had_tool_calls(agent_result=None, event=streamed_event_false) is False
        assert GatewayRunner._turn_had_tool_calls(agent_result=None, event=streamed_event_true) is True

        # Tier 3 fallback to execution_result ContextVar
        tok = execution_result.set({"result": {"messages": history_with_prior_tools, "history_offset": 3}})
        try:
            assert GatewayRunner._turn_had_tool_calls(agent_result=None, event=SimpleNamespace()) is False
        finally:
            execution_result.reset(tok)

        # Viewer automation RPC forwarding (GatewayGoalManager -> session_viewer_automation.invoke)
        runner = SimpleNamespace(_goal_max_turns_from_config=lambda: 20)

        class _LocalConn:
            def call(self, method: str, **params):
                assert method == "session.automation"
                return invoke(
                    runner,
                    params["kind"],
                    params["session_id"],
                    params["call"],
                    params.get("args") or [],
                    params.get("kwargs") or {},
                )

        gw_mgr = GatewayGoalManager("stag-viewer-rpc", _LocalConn())
        gw_mgr.set("Verify viewer RPC tool-call forwarding")
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("continue", "Still needs verification", False, None, False),
        ):
            dec = gw_mgr.evaluate_after_turn("No tools used in CLI turn.", turn_had_tool_calls=False)
        assert dec["should_continue"] is True
        assert gw_mgr.state is not None and gw_mgr.state.consecutive_stagnant_turns == 1


# ──────────────────────────────────────────────────────────────────────
# Slice B — Fallback error & interruption notice skip (-k fallback)
# ──────────────────────────────────────────────────────────────────────


class TestFallbackNoticeSkip:
    def test_fallback_predicate_matches_exact_and_appended_notices_but_not_inline_prose(self) -> None:
        from agent.turn_failure_copy import (
            AUTOMATION_INTERRUPTED_NOTICE,
            FAILED_TURN_NOTICE,
            PARTIAL_FAILED_TURN_NOTICE,
            is_failed_turn_fallback_text,
        )

        for notice in (FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE, AUTOMATION_INTERRUPTED_NOTICE):
            assert is_failed_turn_fallback_text(notice) is True
            assert is_failed_turn_fallback_text(f"  \n{notice}\n  ") is True
            assert is_failed_turn_fallback_text(f"Partial streamed output before crash.\n\n{notice}") is True

        assert is_failed_turn_fallback_text(None) is False
        assert is_failed_turn_fallback_text("") is False
        assert is_failed_turn_fallback_text("   ") is False
        assert is_failed_turn_fallback_text(42) is False
        assert (
            is_failed_turn_fallback_text(
                f'In turn_failure_copy.py, FAILED_TURN_NOTICE is "{FAILED_TURN_NOTICE}" and closes open rows.'
            )
            is False
        )
        assert is_failed_turn_fallback_text(f"Prefix\n{FAILED_TURN_NOTICE}\nTrailing explanation.") is False

    def test_fallback_choke_points_skip_without_burning_turn_or_calling_llm(
        self, isolated_hermes_home: Path
    ) -> None:
        from agent.turn_failure_copy import (
            AUTOMATION_INTERRUPTED_NOTICE,
            FAILED_TURN_NOTICE,
            PARTIAL_FAILED_TURN_NOTICE,
        )
        from hermes_cli.goals import GoalManager, judge_goal

        with patch("agent.auxiliary_client.call_llm", side_effect=AssertionError("judge LLM must not be called")):
            verdict, _reason, pf, wd, tf = judge_goal("Ship feature", FAILED_TURN_NOTICE)
            assert verdict == "skipped"
            assert pf is False and wd is None and tf is False

            mgr = GoalManager(session_id="fb-choke", default_max_turns=10)
            mgr.set("Ship feature")
            for text in (
                FAILED_TURN_NOTICE,
                f"Halfway output\n\n{PARTIAL_FAILED_TURN_NOTICE}",
                AUTOMATION_INTERRUPTED_NOTICE,
            ):
                decision = mgr.evaluate_after_turn(text, turn_had_tool_calls=False)
                assert decision["verdict"] == "skipped"
                assert decision["should_continue"] is False
                assert decision["continuation_prompt"] is None
                assert mgr.state is not None
                assert mgr.state.turns_used == 0
                assert mgr.state.consecutive_stagnant_turns == 0

    @pytest.mark.asyncio
    async def test_fallback_gateway_post_turn_hooks_and_turn_failed_preserve_loop_release_and_handoff(
        self, isolated_hermes_home: Path
    ) -> None:
        from agent.turn_failure_copy import FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
        from gateway.run import GatewayRunner
        from gateway.session_results import execution_result
        from hermes_cli.goals import GoalManager
        from hermes_cli.loops import LoopManager

        # 1. _turn_failed() checks failed, interrupted, and non-handoff completed is False
        for bad_res in (
            {"failed": True, "completed": False},
            {"interrupted": True, "completed": False},
            {"failed": False, "interrupted": False, "completed": False, "turn_exit_reason": "pending_tool_result"},
        ):
            tok = execution_result.set({"result": bad_res})
            try:
                assert GatewayRunner._turn_failed() is True
            finally:
                execution_result.reset(tok)

        # Max-iteration handoff with non-empty summary remains eligible for goal judging
        handoff_res = {
            "failed": False,
            "interrupted": False,
            "completed": False,
            "turn_exit_reason": "max_iterations_reached(50/50)",
            "final_response": "Completed 3 of 4 modules; remaining: wire router.",
        }
        tok = execution_result.set({"result": handoff_res})
        try:
            assert GatewayRunner._turn_failed() is False
        finally:
            execution_result.reset(tok)

        # 2. _run_post_turn_hooks outside owner capture (execution_result is None) with fallback notice:
        #    skips goal continuation completely while STILL releasing an in-flight /loop tick with ""
        runner, adapter, entry, source = _make_gateway_runner("fb-gw-sess")
        goal_mgr = GoalManager(entry.session_id)
        goal_mgr.set("Finish release")

        loop_mgr = LoopManager(session_id=entry.session_id)
        loop_mgr.set("check status", interval_seconds=60, times=3)
        loop_mgr.fire_tick()
        assert loop_mgr.state is not None and loop_mgr.state.awaiting_response is True

        assert execution_result.get() is None
        with patch("hermes_cli.goals.manager.judge_goal", side_effect=AssertionError("goal judge must not run on fallback")):
            await runner._run_post_turn_hooks(
                agent_result={"final_response": f"Partial tool log\n\n{PARTIAL_FAILED_TURN_NOTICE}"},
                source=source,
                is_internal=True,
                event=SimpleNamespace(message_id=None),
            )
            await runner._run_post_turn_hooks(
                agent_result=FAILED_TURN_NOTICE,
                source=source,
                is_internal=False,
                event=SimpleNamespace(message_id="m1"),
            )

        goal_mgr.refresh()
        assert goal_mgr.state is not None and goal_mgr.state.turns_used == 0
        assert adapter._pending_messages == {}

        # /loop tick was released cleanly instead of wedging awaiting_response=True
        reloaded_loop = LoopManager(session_id=entry.session_id)
        assert reloaded_loop.state is not None
        assert reloaded_loop.state.awaiting_response is False

    def test_fallback_tui_gateway_and_classic_cli_surfaces_skip_notices(
        self, isolated_hermes_home: Path
    ) -> None:
        from agent.turn_failure_copy import FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
        from hermes_cli.cli_loops_mixin import CLILoopsMixin
        from hermes_cli.goals import GoalManager
        from tui_gateway.prompt_turn import _is_successful_goal_turn

        # TUI Gateway surface guard
        assert _is_successful_goal_turn({"completed": True}, "complete", FAILED_TURN_NOTICE) is False
        assert (
            _is_successful_goal_turn(
                {"completed": True}, "complete", f"Stream fragment\n\n{PARTIAL_FAILED_TURN_NOTICE}"
            )
            is False
        )
        assert _is_successful_goal_turn({"completed": True}, "complete", "Implemented feature cleanly.") is True

        # Classic CLI surface guard
        mgr = GoalManager("fb-cli-sess")
        mgr.set("Ship CLI fix")

        class _DummyCLI(CLILoopsMixin):
            session_id = "fb-cli-sess"
            _last_turn_interrupted = False
            _last_turn_failed = False
            conversation_history = [{"role": "user", "content": "go"}, {"role": "assistant", "content": FAILED_TURN_NOTICE}]

            def __init__(self) -> None:
                self._pending_input: queue.Queue = queue.Queue()
                self.agent = SimpleNamespace(session_id="fb-cli-sess")

            def _get_goal_manager(self):
                return mgr

            def _last_assistant_response_text(self) -> str:
                return FAILED_TURN_NOTICE

        cli_obj = _DummyCLI()
        with patch("hermes_cli.goals.manager.judge_goal", side_effect=AssertionError("CLI must skip fallback notice")):
            cli_obj._maybe_continue_goal_after_turn()

        assert mgr.state is not None and mgr.state.turns_used == 0
        assert cli_obj._pending_input.empty()


# ──────────────────────────────────────────────────────────────────────
# Slice C1 — Bridge wait-barrier wire contract (-k bridge_barrier)
# ──────────────────────────────────────────────────────────────────────


class TestBridgeBarrierWireContract:
    def test_bridge_barrier_validates_in_session_control_read_and_update_payloads(
        self, isolated_hermes_home: Path
    ) -> None:
        from hermes_cli.goals import GoalManager
        from tui_gateway.contracts.config_free_tier_control import SessionControlReadResult
        from tui_gateway.contracts.events import SessionControlUpdatePayload
        from tui_gateway.methods_session_control import _safe_goal_snapshot

        mgr = GoalManager("bridge-wire-sid")
        mgr.set("Coordinate cross-agent review")
        deadline = time.time() + 600.0
        mgr.wait_on_bridge_correlation(
            "corr-agy-review-42",
            expires_at=deadline,
            reason="awaiting peer bridge REPLY on agent4070",
        )
        assert mgr.state is not None
        goal_snap = _safe_goal_snapshot(mgr.state)
        assert goal_snap is not None
        assert goal_snap["wait_barrier"] == {
            "type": "bridge",
            "target": "corr-agy-review-42",
            "until_at": deadline,
            "reason": "awaiting peer bridge REPLY on agent4070",
        }

        envelope = {
            "control": {
                "goal": goal_snap,
                "loop": None,
                "heartbeat": None,
                "revision": "rev-bridge-1",
                "updated_at": deadline,
            }
        }
        read_res = SessionControlReadResult.model_validate(envelope)
        update_res = SessionControlUpdatePayload.model_validate(envelope)
        for validated in (read_res, update_res):
            assert validated.control.goal is not None
            wb = validated.control.goal.wait_barrier
            assert wb is not None
            assert wb.type == "bridge"
            assert wb.target == "corr-agy-review-42"
            assert wb.until_at == pytest.approx(deadline)
            assert wb.reason == "awaiting peer bridge REPLY on agent4070"

    def test_bridge_barrier_rejects_extra_fields_missing_target_or_bad_until_at(self) -> None:
        from tui_gateway.contracts.config_free_tier_control import GoalSnapshot

        def _base_goal(wait_barrier: dict) -> dict:
            return {
                "title": "Test goal",
                "status": "active",
                "turns_used": 1,
                "max_turns": 10,
                "contract": {},
                "subgoals": [],
                "gates": [],
                "wait_barrier": wait_barrier,
            }

        # Extra unknown field forbidden under Result (extra="forbid")
        with pytest.raises(ValidationError):
            GoalSnapshot.model_validate(
                _base_goal({"type": "bridge", "target": "corr-1", "until_at": 123.0, "reason": "", "unexpected": 1})
            )

        # Missing target rejected
        with pytest.raises(ValidationError):
            GoalSnapshot.model_validate(_base_goal({"type": "bridge", "until_at": 123.0, "reason": ""}))

        # Non-numeric until_at rejected
        with pytest.raises(ValidationError):
            GoalSnapshot.model_validate(
                _base_goal({"type": "bridge", "target": "corr-1", "until_at": "not-a-float", "reason": ""})
            )


# ──────────────────────────────────────────────────────────────────────
# Slice D — Facade export parity & post-turn import resilience (-k facade)
# ──────────────────────────────────────────────────────────────────────


class TestGoalsFacadeContract:
    def test_goals_facade_exports_all_imported_symbols_across_gateway_and_hermes_cli(self) -> None:
        import ast

        import hermes_cli.goals as goals_pkg
        from hermes_cli.goals import manager as goals_manager

        restored_exports = (
            "DEFAULT_MAX_CONSECUTIVE_STAGNANT_TURNS",
            "_JUDGE_FEEDBACK_MAX_CHARS",
            "list_active_bridge_parked_goals",
            "store_has_parked_bridge_goal",
            "turn_messages_have_tool_activity",
        )
        for sym in restored_exports:
            assert sym in goals_pkg.__all__, f"{sym} missing from hermes_cli.goals.__all__"
            assert hasattr(goals_pkg, sym), f"{sym} missing from hermes_cli.goals"
            assert getattr(goals_pkg, sym) is getattr(goals_manager, sym)

        # Shared mutable DB cache & bootstrap helper used by isolated_hermes_home fixtures
        assert goals_pkg._DB_CACHE is goals_manager._DB_CACHE
        assert goals_pkg._get_session_db is goals_manager._get_session_db

        for exported in goals_pkg.__all__:
            assert hasattr(goals_pkg, exported), f"__all__ symbol {exported!r} undefined on hermes_cli.goals"

        repo_root = Path(__file__).resolve().parents[2]
        discovered_symbols: set[str] = set()
        missing_imports: list[str] = []
        for pkg_dir in ("gateway", "hermes_cli", "tui_gateway", "agent"):
            base = repo_root / pkg_dir
            assert base.is_dir(), f"expected package directory {base}"
            for py_file in sorted(base.rglob("*.py")):
                src = py_file.read_text(encoding="utf-8")
                if "hermes_cli" not in src or "goals" not in src:
                    continue
                tree = ast.parse(src, filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module == "hermes_cli.goals":
                        for alias in node.names:
                            assert alias.name != "*", f"wildcard import forbidden in {py_file}:{node.lineno}"
                            discovered_symbols.add(alias.name)
                            if not hasattr(goals_pkg, alias.name):
                                rel = py_file.relative_to(repo_root)
                                missing_imports.append(f"{rel}:{node.lineno} -> {alias.name}")

        assert discovered_symbols >= {
            "turn_messages_have_tool_activity",
            "list_active_bridge_parked_goals",
            "store_has_parked_bridge_goal",
        }
        assert missing_imports == []

    @pytest.mark.asyncio
    async def test_run_turn_post_turn_tool_activity_import_is_suppressed_on_import_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from contextlib import nullcontext

        import hermes_cli.goals as goals_pkg
        from gateway.platforms.event import MessageType
        from gateway.run_turn import GatewayTurnMixin

        source = SessionSource(
            platform=Platform.TELEGRAM,
            user_id="u-guard",
            chat_id="c-guard",
            user_name="tester",
            chat_type="dm",
        )
        prepared = SimpleNamespace(
            history=[],
            message_text="ping",
            context_prompt="",
            title_user_message="ping",
            persist_user_message="ping",
            persist_user_timestamp=0.0,
            persist_user_display_kind=None,
            persistence_owner="gateway",
        )
        session_entry = SimpleNamespace(session_id="sid-guard")

        class _TurnHarness(GatewayTurnMixin):
            def _clear_session_env(self, _tokens) -> None:
                return None

            def _reply_anchor_for_event(self, _event):
                return None

            async def _run_agent(self, **_kwargs):
                return {
                    "messages": [
                        {"role": "user", "content": "ping"},
                        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc-1"}]},
                    ],
                    "history_offset": 0,
                }

            async def _hmwa_stop_typing_for_turn(self, _event, _source) -> None:
                return None

            def _is_session_run_current(self, _key: str, _gen: int) -> bool:
                return False

            def _hmwa_discard_stale_result(self, _source, _key: str, _gen: int) -> None:
                return None

            async def _hmwa_agent_error_reply(self, exc, *_args):
                raise AssertionError(f"post-turn tool-activity import/call escaped suppress guard: {exc!r}") from exc

        def _make_event() -> SimpleNamespace:
            return SimpleNamespace(
                text="ping",
                message_id="m-guard",
                reply_to_message_id=None,
                reply_expected=True,
                message_type=MessageType.TEXT,
                metadata={},
            )

        harness = _TurnHarness()
        with (
            patch(
                "gateway.run_turn_setup_guard.run_preagent_setup",
                return_value=((source, session_entry, "tg:c-guard", prepared, [], object(), ("", source)), None),
            ),
            patch("agent.prerequisite.workflow.proposal_turn", return_value=nullcontext()),
        ):
            ev_ok = _make_event()
            res_ok = await harness._handle_message_with_agent(ev_ok, source, "tg:c-guard", 1)
            assert res_ok is None
            assert ev_ok._goal_turn_had_tool_calls is True

            # Missing attribute / ImportError on hermes_cli.goals must be suppressed and never abort the turn
            monkeypatch.delattr(goals_pkg, "turn_messages_have_tool_activity", raising=False)
            ev_missing = _make_event()
            res = await harness._handle_message_with_agent(ev_missing, source, "tg:c-guard", 1)
            assert res is None
            assert not hasattr(ev_missing, "_goal_turn_had_tool_calls")
