"""No-edit completion checks are opt-in and bound to the active native assignment."""
from types import SimpleNamespace
from contextlib import nullcontext

import pytest

from agent.delegation_context import native_task_intent
from agent.turn_stop_gates import _pre_verify_nudge
from hermes_cli.plugins import PluginManager


@pytest.mark.parametrize("registered,native,paths,attempt,expected", [
    (True, True, [], 0, "pre_verify_no_edits"),
    (False, True, [], 0, None),
    (True, False, [], 0, None),
    (True, True, [], 2, None),
    (True, True, ["report.md"], 0, "pre_verify"),
])
def test_stop_routes_only_to_eligible_subscribers(monkeypatch, registered, native, paths, attempt, expected):
    manager = PluginManager()
    seen = []

    def callback(name):
        def check(**kwargs):
            seen.append((name, kwargs))
            return {"action": "continue", "message": "verify output"}
        return check

    manager._hooks["pre_verify"] = [callback("pre_verify")]
    if registered:
        manager._hooks["pre_verify_no_edits"] = [callback("pre_verify_no_edits")]
    monkeypatch.setattr("hermes_cli.plugins._delivery_manager", lambda: manager)
    monkeypatch.setattr("agent.verify_hooks.max_verify_nudges", lambda: 2)
    agent = SimpleNamespace(session_id="child", _parent_session_id="parent", _resolved_is_coding=False,
                            _turn_file_mutation_paths=set(paths))
    scope = native_task_intent(actor_session_id="child", parent_session_id="parent", goal="Write report.md.", context=None)
    with scope if native else nullcontext():
        message = _pre_verify_nudge(agent, "done", attempt)
    assert [name for name, _ in seen] == ([expected] if expected else [])
    assert message == ("verify output" if expected else None)
    if expected == "pre_verify_no_edits":
        assert seen[0][1]["assignment_id"] and seen[0][1]["changed_paths"] == []


@pytest.mark.parametrize("goal,events,blocked", [
    ("Write proposal.md.", ["failed"], True), ("Summarize findings.", ["failed"], False),
    ("Create proposal.md.", ["write_file"], False),
    ("Create proposal.md.", ["delete_file"], True),
    ("Create proposal.md.", ["move_file"], True),
    ("Create proposal.md.", ["rename_file"], True),
    ("Create proposal.md.", ["write_file", "delete_file"], True),
    ("Create proposal.md.", ["write_file", "rename_file", "write_file"], False),
])
def test_registered_nerve_output_effect(monkeypatch, tmp_path, goal, events, blocked):
    """Run both worktrees together with an isolated manager, no model or gateway."""
    import importlib.util
    import os
    import sys
    from pathlib import Path
    from agent.delegation_context import current_task_intent
    from hermes_cli.plugins import PluginContext, PluginManifest

    root = os.environ.get("NERVE_TASK_INTENT_WORKTREE")
    if not root:
        pytest.skip("set NERVE_TASK_INTENT_WORKTREE for the paired plugin proof")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for key in ("NERVOUS_EVENTS", "OUTCOMES", "POLICY_MEMORY"):
        monkeypatch.setenv("HERMES_NERVE_" + key, str(tmp_path / (key + ".jsonl")))
    assert root is not None
    source = Path(root).resolve()
    spec = importlib.util.spec_from_file_location("paired_nerve", source / "__init__.py", submodule_search_locations=[str(source)])
    assert spec and spec.loader
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    spec.loader.exec_module(plugin)
    nervous = plugin.nervous
    assert Path(nervous.__file__).resolve() == source / "hermes_nerve" / "nervous.py"
    system = nervous.NervousSystem(engine_factory=lambda: pytest.fail("unexpected provider call"))
    # Remote assessment is unrelated to the local integrity decision.
    monkeypatch.setattr(system, "_do_assessment", lambda payload: None)
    monkeypatch.setattr(nervous, "_default", system)
    manager = PluginManager()
    ctx = PluginContext(PluginManifest(name="nerve", source="user"), manager)
    plugin._register_nervous_verify(ctx)
    ctx.register_hook("pre_llm_call", nervous.pre_llm_call)
    ctx.register_hook("post_tool_call", nervous.post_tool_call)
    monkeypatch.setattr("hermes_cli.plugins._delivery_manager", lambda: manager)
    monkeypatch.setattr("agent.verify_hooks.max_verify_nudges", lambda: 2)
    agent = SimpleNamespace(session_id="child", _parent_session_id="parent", _resolved_is_coding=False, _turn_file_mutation_paths=set())
    system.configure(enabled=True, admission_enabled=False, mode="correct_next", local_learning=False, policy_memory_enabled=False)
    try:
        with native_task_intent(actor_session_id="child", parent_session_id="parent", goal=goal, context=None):
            manager.invoke_hook("pre_llm_call", session_id="child", parent_session_id="parent", user_message=goal,
                                turn_id="turn", task_intent=current_task_intent("child", "parent"))
            for event in events:
                args = ({"source": "proposal.md", "destination": "archive.md"} if event in {"move_file", "rename_file"}
                        else {"path": "proposal.md"})
                failed = event == "failed"
                manager.invoke_hook("post_tool_call", session_id="child", turn_id="turn", tool_name="write_file" if failed else event,
                                    args=args, status="error" if failed else "ok", result="failed" if failed else "ok")
                if not failed:
                    agent._turn_file_mutation_paths.add("proposal.md")
            assert system.status(turn_id="turn")["task_intent_disposition"] == "trusted"
            assert system.status(turn_id="turn")["mutation_attempts"] == len(events)
            msg = _pre_verify_nudge(agent, "finished", 0)
            assert (msg is not None and "Do not claim completion" in msg) if blocked else msg is None
    finally:
        system.configure(enabled=False)


def test_pre_verify_and_no_edits_forward_task_id_turn_id_and_turn_provenance_while_preserving_kanban_gate(
    monkeypatch,
):
    from agent.turn_provenance import TurnProvenance, bind_turn_provenance
    from agent.turn_stop_gates import apply_stop_gates

    manager = PluginManager()
    seen = []

    def _make_cb(hook_name, action="none"):
        def _cb(**kwargs):
            seen.append((hook_name, kwargs))
            if action == "continue":
                return {"action": "continue", "message": f"nudge from {hook_name}"}
            return None

        return _cb

    manager._hooks["pre_verify"] = [_make_cb("pre_verify", action="continue")]
    manager._hooks["pre_verify_no_edits"] = [_make_cb("pre_verify_no_edits", action="continue")]
    monkeypatch.setattr("hermes_cli.plugins._delivery_manager", lambda: manager)
    monkeypatch.setattr("agent.verify_hooks.max_verify_nudges", lambda: 2)

    # 1. Host-trusted human turn with 0 edits routes to pre_verify_no_edits with tp:<turn_id> + turn_provenance
    human_agent = SimpleNamespace(
        session_id="sess-pv-human",
        _parent_session_id="",
        platform="cli",
        model="test-model",
        _resolved_is_coding=True,
        _turn_file_mutation_paths=set(),
        _pre_verify_nudges=0,
        _kanban_stop_nudges=0,
        _verification_stop_nudges=0,
        _lsp_turn_end_notes=0,
        _emit_interim_assistant_message=lambda _m: None,
        _flush_messages_to_session_db=lambda *_a: None,
        _interim_content_was_streamed=lambda _t: False,
    )
    human_prov = TurnProvenance(
        session_id="sess-pv-human",
        turn_id="turn-pv-1",
        task_id="task-pv-1",
        principal_kind="human",
        authority_active=True,
    )
    with bind_turn_provenance(human_prov):
        verdict = apply_stop_gates(
            human_agent,
            {"role": "assistant", "content": "All done"},
            final_response="All done",
            messages=[{"role": "user", "content": "Write report.md"}],
            conversation_history=None,
            pending_verification_response=None,
            pending_verification_response_previewed=False,
            effective_task_id="task-pv-1",
        )
    assert verdict.continue_turn is True
    assert len(seen) == 1
    h_name, h_kw = seen[0]
    assert h_name == "pre_verify_no_edits"
    assert h_kw["assignment_id"] == "tp:turn-pv-1"
    assert h_kw["task_id"] == "task-pv-1"
    assert h_kw["turn_id"] == "turn-pv-1"
    assert h_kw["turn_provenance"]["turn_id"] == "turn-pv-1"
    assert h_kw["turn_provenance"]["principal_kind"] == "human"

    # 2. Edited turn routes to pre_verify with task_id, turn_id, and turn_provenance
    seen.clear()
    human_agent._turn_file_mutation_paths = {"src/app.py"}
    human_agent._pre_verify_nudges = 0
    with bind_turn_provenance(human_prov):
        nudge_msg = _pre_verify_nudge(human_agent, "Edited app.py", 0, effective_task_id="task-pv-1")
    assert nudge_msg == "nudge from pre_verify"
    assert len(seen) == 1
    assert seen[0][0] == "pre_verify"
    assert seen[0][1]["task_id"] == "task-pv-1"
    assert seen[0][1]["turn_id"] == "turn-pv-1"
    assert seen[0][1]["turn_provenance"]["session_id"] == "sess-pv-human"
    assert "assignment_id" not in seen[0][1]

    # 3. Peer bridge turn with 0 edits NEVER triggers pre_verify_no_edits
    seen.clear()
    peer_agent = SimpleNamespace(
        session_id="sess-pv-peer",
        _parent_session_id="",
        platform="api_server",
        model="test-model",
        _resolved_is_coding=True,
        _turn_file_mutation_paths=set(),
    )
    peer_prov = TurnProvenance(
        session_id="sess-pv-peer",
        turn_id="turn-pv-peer",
        task_id="task-pv-peer",
        principal_kind="peer_bridge",
        is_bot_author=True,
        bridge_intent="REPLY",
        execution_posture="terminal_or_relay",
        authority_active=True,
    )
    with bind_turn_provenance(peer_prov):
        assert _pre_verify_nudge(peer_agent, "Relay summary", 0, effective_task_id="task-pv-peer") is None
    assert seen == []

    # 4. Kanban stop gate remains independent when pre_verify returns None
    manager._hooks["pre_verify_no_edits"] = [_make_cb("pre_verify_no_edits", action="none")]
    monkeypatch.setattr("agent.kanban_stop.build_kanban_stop_nudge", lambda **_kw: "Call kanban_complete first.")
    kb_agent = SimpleNamespace(
        session_id="sess-pv-kb",
        _parent_session_id="",
        platform="cli",
        model="test-model",
        _resolved_is_coding=True,
        _turn_file_mutation_paths=set(),
        _pre_verify_nudges=0,
        _kanban_stop_nudges=0,
        _verification_stop_nudges=0,
        _lsp_turn_end_notes=0,
        _emit_interim_assistant_message=lambda _m: None,
        _flush_messages_to_session_db=lambda *_a: None,
        _interim_content_was_streamed=lambda _t: False,
        _emit_diagnostic_status=lambda _s: None,
    )
    kb_prov = TurnProvenance(
        session_id="sess-pv-kb",
        turn_id="turn-pv-kb",
        task_id="CARD-99",
        principal_kind="kanban_worker",
        authority_active=True,
    )
    final_msg = {"role": "assistant", "content": "Finished card"}
    with bind_turn_provenance(kb_prov):
        kb_verdict = apply_stop_gates(
            kb_agent,
            final_msg,
            final_response="Finished card",
            messages=[{"role": "user", "content": "work kanban task CARD-99"}],
            conversation_history=None,
            pending_verification_response=None,
            pending_verification_response_previewed=False,
            effective_task_id="CARD-99",
        )
    assert kb_verdict.continue_turn is True
    assert final_msg["finish_reason"] == "kanban_terminal_required"
