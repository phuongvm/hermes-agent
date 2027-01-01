"""Tests for the decomposer module + `hermes kanban decompose` CLI surface.

The auxiliary LLM client is mocked — no network calls. Tests exercise the
prompt plumbing, response parsing, DB writes (via the real DB helper),
and the assignee-fallback logic.
"""

from __future__ import annotations

import json as jsonlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as decomp


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    # decompose_task now routes through call_llm (see #35566) — mock it at
    # the source module so task config, extra_body, and retries stay out of
    # unit-test scope.
    return patch(
        "agent.auxiliary_client.call_llm",
        return_value=_fake_aux_response(content),
    )


def _patch_list_profiles(names: list[str]):
    """Pretend the named profiles exist. The decomposer uses
    profiles_mod.list_profiles() to build the roster + valid-set, and
    profiles_mod.profile_exists() to resolve orchestrator/default."""
    from types import SimpleNamespace
    fake_profiles = [
        SimpleNamespace(
            name=n, is_default=(i == 0), description=f"desc for {n}",
            description_auto=False, model="m", provider="p", skill_count=1,
        )
        for i, n in enumerate(names)
    ]
    return [
        patch("hermes_cli.profiles.list_profiles", return_value=fake_profiles),
        patch("hermes_cli.profiles.profile_exists", side_effect=lambda x: x in names),
        patch("hermes_cli.profiles.get_active_profile_name", return_value=names[0] if names else "default"),
    ]


@pytest.mark.parametrize("reply", [
    '{"fanout": true, "tasks": [{"title": "research", "body": "look it up"}, {"title": "bui',
    '{fanout: true, tasks: [{"title": "research", "body": "x"}, {"title": "build", "body": "y"}]}',
    "{'fanout': true, 'tasks': [{\"title\": \"research\", \"body\": \"x\"}]}",
    '{ // plan\n"tasks": [{"title": "research", "body": "x"}, {"title": "build", "body": "y"}]}',
    '{{ "title": "research", "body": "x" }, {"title": "build", "body": "y"}}',
    'Tasks:\n[{"title": "research", "body": "x"}, {"title": "build", "body": "y"}]',
    '[{"title": "research", "body": "x"}, {"title": "bui',
    '{"title": "research", "body": "x"}\n{"title": "build", "body": "y"}',
    '{"title": "research", "body": "x"}, "tasks": [{"title": "build", "body": "y"}]}',
], ids=["cut_off", "bare_keys", "single_quotes", "comment", "double_brace", "array", "cut_off_array", "one_per_line", "closed_early"])
def test_reply_holding_several_tasks_is_never_read_as_its_first(kanban_home, reply):
    """When the whole reply is not one object, the objects inside it are only parts of the plan. Taking one
    would replace the card with its first subtask and drop the rest."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship a feature", triage=True)
    patches = _patch_list_profiles(["orchestrator", "researcher"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(reply):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()
    assert not outcome.ok and "malformed JSON" in outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert (task.title, task.status) == ("ship a feature", "triage")


def test_decompose_with_fanout_creates_children(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship a feature", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "researcher", "parents": []},
            {"title": "build", "body": "code it", "assignee": "engineer", "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "researcher", "engineer"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert outcome.fanout is True
    assert outcome.child_ids and len(outcome.child_ids) == 2

    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert root.status == "todo"
    assert c0.status == "ready"
    assert c1.status == "todo"
    assert c0.assignee == "researcher"
    assert c1.assignee == "engineer"


def test_decompose_fanout_children_inherit_root_assignee_when_unrouted(kanban_home):
    """Unrouted children fall back to the ROOT task's assignee, not
    the decomposer's active profile (#114294). The active profile here is ``private``
    (an incognito profile with no credentials), so the old fallback spawned
    workers that deadlocked on capability blockers."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="zdr", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    # get_active_profile_name() is mocked to names[0] = "private" — the
    # global default chain would resolve there without kanban.default_assignee.
    patches = _patch_list_profiles(["private", "zdr"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "zdr"
    assert c1.assignee == "zdr"
    # Same class for the root: no ``orchestrator_profile`` must not hand the
    # orchestration card to the dispatcher's own (here: incognito) profile.
    assert root.assignee == "zdr"


def test_decompose_explicit_default_assignee_wins_over_root_assignee(kanban_home):
    """An explicitly configured ``kanban.default_assignee`` stays
    authoritative for unroutable children; the root task's assignee only
    fills in when no explicit default is set (explicit config → card
    assignee → active profile)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="engineer", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["engineer", "docs", "private"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "docs"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "docs"
    assert c1.assignee == "docs"


def test_decompose_fanout_false_invalid_llm_assignee_uses_default(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="route me safely", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Tightened title",
        "body": "Route to fallback.",
        "assignee": "made_up",
    })

    patches = _patch_list_profiles(["orchestrator", "fallback"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "fallback"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task is not None
    assert task.assignee == "fallback"


def test_load_routing_falls_back_to_defaults_when_config_unreadable(kanban_home, monkeypatch):
    """decompose_task promises ok=False on expected failures; a config read that raises (missing
    profile home, HomeInitializationError) must not escape _load_routing as an exception."""
    from hermes_cli import config as config_mod

    def _boom():
        raise FileNotFoundError("profile home is gone")

    monkeypatch.setattr(config_mod, "load_config_readonly", _boom)
    routing = decomp._load_routing()
    assert routing.default_assignee == "default" and routing.auto_promote is True


def test_decompose_returns_false_when_task_not_triage(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x")  # ready, not triage

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()
    assert outcome.ok is False



def test_decompose_guards_crew_contracts_and_supports_force_only_on_non_crew_loops(kanban_home, capsys):
    import argparse
    from hermes_cli import kanban as kanban_cli

    def _run_cli(*argv: str) -> int:
        root = argparse.ArgumentParser()
        subp = root.add_subparsers(dest="cmd")
        kanban_cli.build_parser(subp)
        ns = root.parse_args(["kanban", *argv])
        return kanban_cli.kanban_command(ns)

    assert "Crew" in decomp._SYSTEM_PROMPT
    assert "block_loop_detected" in decomp._SYSTEM_PROMPT

    with kbc.connect() as conn:
        crew_tid = kb.create_task(
            conn,
            title="crew card",
            body="Role: worker\nVerify: independent\nGOAL: do work\nDone when: rc=0\n",
            triage=True,
        )
        plain_goal_tid = kb.create_task(
            conn,
            title="plain goal card",
            body="Goal: write helper\nDone when: unit test passes\n",
            triage=True,
        )
        loop_tid = kb.create_task(conn, title="looped non-crew card", assignee="orchestrator")
        assert kb.block_task(conn, loop_tid, reason="stall 1", kind="transient") is True
        assert kb.unblock_task(conn, loop_tid) is True
        assert kb.block_task(conn, loop_tid, reason="stall 2", kind="transient") is True
        assert kb.get_task(conn, loop_tid).status == "triage"

    llm_single = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Tightened task",
        "body": "**Goal**\nShip it.",
        "assignee": "orchestrator",
    })
    mock_llm = MagicMock(return_value=_fake_aux_response(llm_single))

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        with patch("agent.auxiliary_client.call_llm", mock_llm):
            # Crew card is guarded even with force=True (and via _apply_single / _apply_fanout)
            out_crew = decomp.decompose_task(crew_tid, author="me", force=True)
            assert out_crew.ok is False
            assert "crew_contract_guarded" in out_crew.reason
            assert mock_llm.call_count == 0

            with kbc.connect() as conn:
                crew_row = kb.get_task(conn, crew_tid)
            routing = decomp._load_routing(root_assignee="orchestrator")
            assert decomp._apply_single(crew_row, {"title": "x", "body": "y"}, routing, "me", force=True).ok is False
            assert decomp._apply_fanout(
                crew_tid,
                {"tasks": [{"title": "c1", "body": "b1", "assignee": "orchestrator", "parents": []}]},
                routing,
                "me",
                force=True,
            ).ok is False

            # Plain Goal + Done when card is NOT falsely blocked
            out_plain = decomp.decompose_task(plain_goal_tid, author="me")
            assert out_plain.ok is True
            assert mock_llm.call_count == 1

            # Non-Crew block_loop_detected card refuses default CLI decompose, succeeds with --force
            rc_no_force = _run_cli("decompose", loop_tid, "--json")
            assert rc_no_force == 1
            assert mock_llm.call_count == 1

            rc_force = _run_cli("decompose", loop_tid, "--force", "--json")
            assert rc_force == 0
            assert mock_llm.call_count == 2
    finally:
        for p in patches:
            p.stop()

    with kbc.connect() as conn:
        assert kb.get_task(conn, crew_tid).status == "triage"
        assert kb.get_task(conn, loop_tid).status in {"todo", "ready"}
