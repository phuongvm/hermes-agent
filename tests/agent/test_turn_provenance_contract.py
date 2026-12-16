"""TDD contract tests for host TurnProvenance lifecycle, compression rebinding, fork masking, and hook delivery (Task 2.3)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextvars
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent.compression_session_identity import activate_compressed_segment
from agent.delegation_context import current_task_intent, native_task_intent
from agent.turn_context import _collect_pre_llm_call_context
from agent.turn_provenance import (
    EXPECTED_WIRE_KEYS,
    TurnProvenance,
    bind_turn_provenance,
    close_turn_provenance_for_agent,
    derive_and_enter_turn_provenance,
    derive_turn_provenance,
    get_active_turn_provenance,
    get_active_turn_provenance_wire,
    is_turn_provenance_masked,
    masked_turn_provenance,
    rebind_compressed_turn_provenance,
    update_turn_provenance_release_verified,
)
from gateway.session_operator import handoff_provenance_turn_scope
from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest, get_pre_tool_call_directive
from tools.calls import _emit_post_tool_call_hook


LOCKED_17_KEYS = {
    "schema_version",
    "session_id",
    "previous_session_id",
    "turn_id",
    "task_id",
    "principal_kind",
    "is_bot_author",
    "bridge_intent",
    "safety_mode",
    "execution_posture",
    "correlation_id",
    "mission_id",
    "authoritative_goal_text",
    "authorized_roots",
    "explicit_pinned_paths",
    "release_receipt_verified",
    "authority_active",
}


class TestTurnProvenanceWireSchemaAndPrincipals:
    def test_wire_dict_matches_locked_17_key_json_contract_and_all_principal_kinds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert set(EXPECTED_WIRE_KEYS) == LOCKED_17_KEYS

        # 1. Default human interactive turn
        human_prov = derive_turn_provenance(
            session_id="sess-human-1",
            turn_id="turn-human-1",
            task_id="task-human-1",
            platform="cli",
            authorized_roots=[str(tmp_path)],
        )
        wire = human_prov.to_wire_dict()
        assert set(wire.keys()) == LOCKED_17_KEYS
        assert json.loads(json.dumps(wire)) == wire
        assert wire["schema_version"] == 1
        assert wire["principal_kind"] == "human"
        assert wire["is_bot_author"] is False
        assert wire["bridge_intent"] == "NONE"
        assert wire["safety_mode"] == "standard"
        assert wire["execution_posture"] == "interactive_task"
        assert wire["previous_session_id"] == ""
        assert wire["correlation_id"] == ""
        assert wire["mission_id"] == ""
        assert wire["authoritative_goal_text"] is None
        assert wire["authorized_roots"] == [str(tmp_path.resolve())]
        assert wire["explicit_pinned_paths"] == []
        assert wire["release_receipt_verified"] is False
        assert wire["authority_active"] is True

        # 2. Peer bridge admission (active vs historical replay)
        committed_handoff = {
            "schema_version": 1,
            "principal_kind": "peer_bridge",
            "is_bot_author": True,
            "bridge_intent": "REPLY",
            "delivery_mode": "agent_turn",
            "safety_mode": "worktree_auto_iterate",
            "execution_posture": "authorized_worktree_apply",
            "correlation_id": "corr-tp-1",
            "mission_id": "msn-tp-1",
            "authoritative_goal_text": "Fix handoff provenance bug",
            "authorized_roots": [str(tmp_path.resolve())],
            "explicit_pinned_paths": ["gateway/session_authority.py"],
            "authority_active": True,
        }
        with handoff_provenance_turn_scope("adm-live-1", committed_handoff, status="started"):
            bridge_live = derive_turn_provenance(
                session_id="sess-bridge-1",
                turn_id="turn-bridge-1",
                task_id="task-bridge-1",
                turn_author={"id": "antigravity:agent4070", "name": "AGY", "is_bot": True},
            )
            bw = bridge_live.to_wire_dict()
            assert bw["principal_kind"] == "peer_bridge"
            assert bw["is_bot_author"] is True
            assert bw["bridge_intent"] == "REPLY"
            assert bw["safety_mode"] == "worktree_auto_iterate"
            assert bw["execution_posture"] == "authorized_worktree_apply"
            assert bw["correlation_id"] == "corr-tp-1"
            assert bw["mission_id"] == "msn-tp-1"
            assert bw["authoritative_goal_text"] == "Fix handoff provenance bug"
            assert bw["explicit_pinned_paths"] == ["gateway/session_authority.py"]
            assert bw["authority_active"] is True

        with handoff_provenance_turn_scope("adm-replay-1", committed_handoff, status="terminal", is_replay=True):
            bridge_replay = derive_turn_provenance(
                session_id="sess-bridge-1",
                turn_id="turn-bridge-replay",
                task_id="task-bridge-replay",
            )
            rw = bridge_replay.to_wire_dict()
            assert rw["principal_kind"] == "peer_bridge"
            assert rw["correlation_id"] == "corr-tp-1"
            assert rw["mission_id"] == "msn-tp-1"
            assert rw["authority_active"] is False
            assert rw["release_receipt_verified"] is False

        # 3. Trusted subagent delegation via native_task_intent
        with native_task_intent(
            actor_session_id="sess-child-1",
            parent_session_id="sess-parent-1",
            goal="Implement parser tests",
            context="ctx",
        ):
            sub_prov = derive_turn_provenance(
                session_id="sess-child-1",
                turn_id="turn-sub-1",
                task_id="task-sub-1",
                parent_session_id="sess-parent-1",
            )
            assert sub_prov.principal_kind == "subagent_delegate"
            assert sub_prov.authoritative_goal_text == "Implement parser tests"
            assert sub_prov.execution_posture == "interactive_task"

        # 4. Kanban worker turn
        monkeypatch.setenv("HERMES_KANBAN_TASK", "CARD-42")
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(tmp_path))
        kb_prov = derive_turn_provenance(
            session_id="sess-kb-1",
            turn_id="turn-kb-1",
            task_id="CARD-42",
        )
        assert kb_prov.principal_kind == "kanban_worker"
        assert str(tmp_path.resolve()) in kb_prov.authorized_roots
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.delenv("HERMES_KANBAN_WORKSPACE", raising=False)

        # 5. Cron and internal system notification turns
        cron_prov = derive_turn_provenance(
            session_id="sess-cron-1",
            turn_id="turn-cron-1",
            task_id="task-cron-1",
            platform="cron",
        )
        assert cron_prov.principal_kind == "cron"

        sys_prov = derive_turn_provenance(
            session_id="sess-sys-1",
            turn_id="turn-sys-1",
            task_id="task-sys-1",
            display_kind="internal_notification",
        )
        assert sys_prov.principal_kind == "system"


class TestCompressionRebindingAndAgentReuse:
    def test_atomic_rebind_on_activate_compressed_segment_retires_old_id_and_rejects_conflicts(
        self,
    ) -> None:
        agent = SimpleNamespace(session_id="seg-old", _parent_session_id="parent-1")
        with native_task_intent(
            actor_session_id="seg-old",
            parent_session_id="parent-1",
            goal="Survive mid-turn compression",
            context=None,
        ) as intent:
            assert intent is not None
            prov = derive_turn_provenance(
                session_id="seg-old",
                turn_id="turn-rot-1",
                task_id="task-rot-1",
                parent_session_id="parent-1",
            )
            with bind_turn_provenance(prov):
                assert get_active_turn_provenance("seg-old", "turn-rot-1") is not None

                # Atomic rebind via activate_compressed_segment
                activate_compressed_segment(agent, "seg-old", "seg-new")
                assert agent.session_id == "seg-new"
                assert current_task_intent("seg-old", "parent-1") is None
                assert current_task_intent("seg-new", "parent-1") is intent

                # Old session_id ceases authenticating immediately
                assert get_active_turn_provenance("seg-old") is None
                assert get_active_turn_provenance("seg-old", "turn-rot-1") is None

                rebound = get_active_turn_provenance("seg-new", "turn-rot-1")
                assert rebound is not None
                assert rebound.turn_id == "turn-rot-1"
                assert rebound.session_id == "seg-new"
                assert rebound.previous_session_id == "seg-old"
                assert rebound.authoritative_goal_text == "Survive mid-turn compression"

                # Reject empty IDs and same-ID no-ops
                assert rebind_compressed_turn_provenance("seg-new", "") is None
                assert rebind_compressed_turn_provenance("", "seg-3") is None
                assert rebind_compressed_turn_provenance("seg-new", "seg-new") is None

        # Closed scope: old and new are both inactive, late rebind rejected
        assert get_active_turn_provenance("seg-new") is None
        assert rebind_compressed_turn_provenance("seg-new", "seg-late") is None

        # Subsequent independent human turn on seg-new starts clean (no inherited authority or previous_session_id)
        next_human = derive_turn_provenance(
            session_id="seg-new",
            turn_id="turn-human-after",
            task_id="task-human-after",
        )
        with bind_turn_provenance(next_human):
            live = get_active_turn_provenance("seg-new", "turn-human-after")
            assert live is not None
            assert live.principal_kind == "human"
            assert live.previous_session_id == ""
            assert live.authoritative_goal_text is None

    def test_rebind_rejects_conflicting_occupied_destination_from_another_turn(self) -> None:
        other = TurnProvenance(session_id="occupied-dest", turn_id="turn-other", task_id="task-other")
        mine = TurnProvenance(session_id="source-seg", turn_id="turn-mine", task_id="task-mine")
        with bind_turn_provenance(other):
            with bind_turn_provenance(mine):
                assert rebind_compressed_turn_provenance("source-seg", "occupied-dest") is None
                # Destination remains owned by turn-other
                dest = get_active_turn_provenance("occupied-dest")
                assert dest is not None and dest.turn_id == "turn-other"

    def test_build_turn_context_recovers_rotated_session_before_binding_turn_provenance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.agent.test_turn_context import _FakeAgent, _build
        import agent.turn_context as tc_mod

        agent = _FakeAgent()
        agent.session_id = "stale-parent-seg"
        monkeypatch.setattr("agent.auxiliary_client.set_runtime_main", lambda *a, **k: None)

        def _fake_recover(target_agent: Any) -> list[dict[str, Any]]:
            target_agent.session_id = "recovered-child-seg"
            return [{"role": "user", "content": "prior"}]

        monkeypatch.setattr(tc_mod, "recover_rotated_compression_session", _fake_recover)
        ctx = _build(agent, user_message="Hello child segment", task_id="task-rec-1")
        try:
            assert get_active_turn_provenance("stale-parent-seg") is None
            bound = get_active_turn_provenance("recovered-child-seg", ctx.turn_id)
            assert bound is not None
            assert bound.session_id == "recovered-child-seg"
            assert bound.previous_session_id == ""
            assert bound.task_id == "task-rec-1"
        finally:
            close_turn_provenance_for_agent(agent)

    def test_cached_agent_reuse_cleans_up_peer_provenance_before_human_turn(self) -> None:
        cached_agent = SimpleNamespace(session_id="sess-cached-1")
        committed_handoff = {
            "schema_version": 1,
            "principal_kind": "peer_bridge",
            "is_bot_author": True,
            "bridge_intent": "FYI",
            "safety_mode": "read_only_default",
            "execution_posture": "terminal_or_relay",
            "correlation_id": "corr-cached-1",
            "mission_id": "",
            "authoritative_goal_text": None,
            "authorized_roots": [],
            "explicit_pinned_paths": [],
            "authority_active": True,
        }
        with handoff_provenance_turn_scope("adm-cached-1", committed_handoff, status="started"):
            derive_and_enter_turn_provenance(
                cached_agent,
                session_id="sess-cached-1",
                turn_id="turn-peer-1",
                task_id="task-peer-1",
                turn_author={"id": "antigravity:node", "name": "Peer", "is_bot": True},
            )
            p1 = get_active_turn_provenance("sess-cached-1", "turn-peer-1")
            assert p1 is not None and p1.principal_kind == "peer_bridge"
        close_turn_provenance_for_agent(cached_agent)
        assert get_active_turn_provenance("sess-cached-1") is None

        # Next turn on the exact same cached agent object is a clean human turn
        derive_and_enter_turn_provenance(
            cached_agent,
            session_id="sess-cached-1",
            turn_id="turn-human-2",
            task_id="task-human-2",
        )
        try:
            p2 = get_active_turn_provenance("sess-cached-1", "turn-human-2")
            assert p2 is not None
            assert p2.principal_kind == "human"
            assert p2.is_bot_author is False
            assert p2.correlation_id == ""
        finally:
            close_turn_provenance_for_agent(cached_agent)


class TestDetachedForkAndSideQuestionMasking:
    def test_masked_context_fences_parent_provenance_across_copied_contexts_and_threads(self) -> None:
        parent_agent = SimpleNamespace(session_id="sess-parent-live")
        parent_prov = TurnProvenance(
            session_id="sess-parent-live",
            turn_id="turn-parent-live",
            task_id="task-parent-live",
            principal_kind="human",
            release_receipt_verified=True,
            authority_active=True,
        )
        with bind_turn_provenance(parent_prov):
            captured_ctx = contextvars.copy_context()

            def _detached_worker() -> dict[str, Any]:
                with masked_turn_provenance():
                    assert is_turn_provenance_masked() is True
                    # Reading parent session_id yields masked authority_active=False, release_receipt_verified=False
                    observed = get_active_turn_provenance_wire("sess-parent-live")
                    # Attempting to mint human provenance or mutate release verification inside fork is fenced
                    fork_agent = SimpleNamespace(session_id="sess-parent-live")
                    derive_and_enter_turn_provenance(
                        fork_agent,
                        session_id="sess-parent-live",
                        turn_id="turn-fork-1",
                        task_id="task-fork-1",
                        release_receipt_verified=True,
                    )
                    fork_wire = get_active_turn_provenance_wire("sess-parent-live", "turn-fork-1")
                    mut_res = update_turn_provenance_release_verified("sess-parent-live", "turn-parent-live", False)
                    reb_res = rebind_compressed_turn_provenance("sess-parent-live", "sess-hijack")
                    close_turn_provenance_for_agent(fork_agent)
                    return {
                        "observed": observed,
                        "fork_wire": fork_wire,
                        "mut_res": mut_res,
                        "reb_res": reb_res,
                    }

            with ThreadPoolExecutor(max_workers=1) as pool:
                out = pool.submit(captured_ctx.copy().run, _detached_worker).result()

            assert out["observed"] is not None
            assert out["observed"]["authority_active"] is False
            assert out["observed"]["release_receipt_verified"] is False
            assert out["fork_wire"] is not None
            assert out["fork_wire"]["authority_active"] is False
            assert out["fork_wire"]["release_receipt_verified"] is False
            assert out["mut_res"] is None
            assert out["reb_res"] is None

            # Parent thread provenance and release receipt verification remain 100% intact!
            still_live = get_active_turn_provenance("sess-parent-live", "turn-parent-live")
            assert still_live is not None
            assert still_live.authority_active is True
            assert still_live.release_receipt_verified is True


class TestAdditiveHookDelivery:
    def test_pre_llm_pre_tool_and_post_tool_hooks_deliver_turn_provenance_wire_dict_and_preserve_persist_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = PluginManager()
        ctx = PluginContext(PluginManifest(name="prov-probe", source="user"), manager)
        received: list[tuple[str, dict[str, Any] | None]] = []

        ctx.register_hook(
            "pre_llm_call",
            lambda turn_provenance=None, **kw: received.append(("pre_llm_call", turn_provenance)),
        )
        ctx.register_hook(
            "pre_tool_call",
            lambda turn_provenance=None, **kw: received.append(("pre_tool_call", turn_provenance)),
        )
        ctx.register_hook(
            "post_tool_call",
            lambda turn_provenance=None, **kw: received.append(("post_tool_call", turn_provenance)),
        )
        monkeypatch.setattr("hermes_cli.plugins._delivery_manager", lambda: manager)

        agent = SimpleNamespace(
            session_id="sess-hooks-1",
            model="test-model",
            platform="cli",
            _parent_session_id="",
            _user_id="user-1",
            _persist_disabled=False,
        )
        prov = derive_turn_provenance(
            session_id="sess-hooks-1",
            turn_id="turn-hooks-1",
            task_id="task-hooks-1",
            platform="cli",
        )
        with bind_turn_provenance(prov):
            _collect_pre_llm_call_context(
                agent,
                effective_task_id="task-hooks-1",
                turn_id="turn-hooks-1",
                original_user_message="Run tests",
                messages=[{"role": "user", "content": "Run tests"}],
                conversation_history=None,
            )

            # Execute pre_tool_call and post_tool_call on a separate worker thread (like concurrent tool execution)
            def _worker_tool_hooks() -> None:
                get_pre_tool_call_directive(
                    "read_file",
                    {"path": "README.md"},
                    session_id="sess-hooks-1",
                    turn_id="turn-hooks-1",
                    task_id="task-hooks-1",
                    tool_call_id="call-1",
                )
                _emit_post_tool_call_hook(
                    function_name="read_file",
                    function_args={"path": "README.md"},
                    result="ok",
                    session_id="sess-hooks-1",
                    turn_id="turn-hooks-1",
                    task_id="task-hooks-1",
                    tool_call_id="call-1",
                )

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(_worker_tool_hooks).result()

            # Preserve _persist_disabled short-circuit verbatim on detached forks
            detached_agent = SimpleNamespace(
                session_id="sess-hooks-1",
                model="test-model",
                platform="cli",
                _persist_disabled=True,
            )
            assert (
                _collect_pre_llm_call_context(
                    detached_agent,
                    effective_task_id="task-hooks-1",
                    turn_id="turn-hooks-1",
                    original_user_message="Fork prompt",
                    messages=[],
                    conversation_history=None,
                )
                == ""
            )

        assert [name for name, _ in received] == ["pre_llm_call", "pre_tool_call", "post_tool_call"]
        for _hook_name, payload in received:
            assert isinstance(payload, dict)
            assert set(payload.keys()) == LOCKED_17_KEYS
            assert payload["session_id"] == "sess-hooks-1"
            assert payload["turn_id"] == "turn-hooks-1"
            assert payload["task_id"] == "task-hooks-1"
            assert payload["principal_kind"] == "human"
            assert payload["authority_active"] is True
