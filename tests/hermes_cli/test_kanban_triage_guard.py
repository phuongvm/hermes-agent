"""Tests for Kanban Crew auto-decompose board metadata & shared triage guard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_legacy_crew_board_metadata_defaults_auto_decompose_false(kanban_home):
    from hermes_cli.kanban_triage_guard import board_allows_auto_decompose

    # Simulate legacy crew board.json written before auto_decompose existed.
    crew_dir = kb.board_dir("crew")
    crew_dir.mkdir(parents=True, exist_ok=True)
    (crew_dir / "board.json").write_text(
        json.dumps({"slug": "crew", "name": "Crew", "archived": False}),
        encoding="utf-8",
    )

    meta = kb.read_board_metadata("crew")
    assert meta["slug"] == "crew"
    assert meta["auto_decompose"] is False
    assert board_allows_auto_decompose(meta, global_enabled=True) is False

    # Synthesized metadata when crew/board.json does not exist yet also defaults False.
    missing_crew = kb.board_dir("crew") / "board.json"
    missing_crew.unlink()
    synthesized = kb.read_board_metadata("crew")
    assert synthesized["auto_decompose"] is False
    assert board_allows_auto_decompose(synthesized, global_enabled=True) is False


def test_non_crew_board_inherits_global_until_explicitly_overridden(kanban_home):
    from hermes_cli.kanban_triage_guard import board_allows_auto_decompose

    default_meta = kb.read_board_metadata("default")
    assert default_meta["auto_decompose"] is None
    assert board_allows_auto_decompose(default_meta, global_enabled=True) is True
    assert board_allows_auto_decompose(default_meta, global_enabled=False) is False

    written = kb.write_board_metadata("default", auto_decompose=False)
    assert written["auto_decompose"] is False
    assert board_allows_auto_decompose(written, global_enabled=True) is False

    raw_on_disk = json.loads(kb.board_metadata_path("default").read_text(encoding="utf-8"))
    assert raw_on_disk["auto_decompose"] is False
    assert "db_path" not in raw_on_disk

    # Subsequent write without auto_decompose preserves existing False.
    renamed = kb.write_board_metadata("default", name="Main Board")
    assert renamed["auto_decompose"] is False
    assert kb.read_board_metadata("default")["auto_decompose"] is False

    # Explicit True on crew overrides the default False.
    kb.write_board_metadata("crew", auto_decompose=True)
    crew_enabled = kb.read_board_metadata("crew")
    assert crew_enabled["auto_decompose"] is True
    assert board_allows_auto_decompose(crew_enabled, global_enabled=False) is True


def test_has_crew_contract_signature_requires_distinctive_crew_header():
    from hermes_cli.kanban_triage_guard import has_crew_contract_signature

    # Distinctive Crew headers combined with >=2 canonical headers -> True
    assert has_crew_contract_signature("Role: worker\nGOAL: fix parser\n") is True
    assert has_crew_contract_signature("Verify: independent\nDone when: pytest passes\n") is True
    assert has_crew_contract_signature("GOAL: add guard\nproof command: pytest -q\n") is True
    assert has_crew_contract_signature("Goal: ship docs\nLands at: docs/arch.md\n") is True
    assert has_crew_contract_signature("**Role:** content\n**Verify:** dual\n") is True

    # Plain non-Crew prose without Crew-distinctive key -> False
    assert has_crew_contract_signature("Goal: clean up imports\nDone when: flake8 passes\n") is False
    assert has_crew_contract_signature("Goal: speed up API\nBudget: 50000\nDone when: p95 < 20ms\n") is False

    # Unrecognized Role/Verify values or <2 headers -> False
    assert has_crew_contract_signature("Role: admin\nGoal: add RBAC\n") is False
    assert has_crew_contract_signature("Verify: manual QA\nGoal: check button\n") is False
    assert has_crew_contract_signature("Role: worker\n") is False
    assert has_crew_contract_signature("") is False


def test_is_crew_contract_or_loop_guarded_predicates_and_force_boundary(kanban_home):
    from types import SimpleNamespace
    from hermes_cli.kanban_triage_guard import is_crew_contract_or_loop_guarded

    plain_task = SimpleNamespace(id="t_plain", body="Goal: build CLI\nDone when: tests pass\n")
    crew_task = SimpleNamespace(
        id="t_crew",
        body="Role: worker\nVerify: independent\nGOAL: fix loop\nDone when: rc=0\n",
    )

    # 1. Board opt-out (e.g. crew board) is never bypassed, even with force=True
    crew_meta = kb.read_board_metadata("crew")
    assert is_crew_contract_or_loop_guarded(plain_task, board_meta=crew_meta) == (
        True,
        "board_auto_decompose_disabled",
    )
    assert is_crew_contract_or_loop_guarded(plain_task, board_meta=crew_meta, force=True) == (
        True,
        "board_auto_decompose_disabled",
    )

    # 2. Crew contract signature & Crew events are never bypassed by force=True
    default_meta = kb.read_board_metadata("default")
    assert is_crew_contract_or_loop_guarded(crew_task, board_meta=default_meta, force=True) == (
        True,
        "crew_contract_guarded",
    )
    assert is_crew_contract_or_loop_guarded(
        plain_task,
        events=[{"kind": "crew_decision"}],
        board_meta=default_meta,
        force=True,
    ) == (True, "crew_contract_guarded")
    assert is_crew_contract_or_loop_guarded(
        plain_task,
        events=[SimpleNamespace(kind="proof_confirm")],
        board_meta=default_meta,
        force=True,
    ) == (True, "crew_contract_guarded")
    # Even if a Crew card also has block_loop_detected, force=True MUST NOT bypass it
    assert is_crew_contract_or_loop_guarded(
        crew_task,
        events=[{"kind": "block_loop_detected"}],
        board_meta=default_meta,
        force=True,
    ) == (True, "crew_contract_guarded")

    # 3. Non-Crew block_loop_detected requires force=True to un-strand
    assert is_crew_contract_or_loop_guarded(
        plain_task,
        events=[{"kind": "block_loop_detected"}],
        board_meta=default_meta,
        force=False,
    ) == (True, "block_loop_detected_requires_force")
    assert is_crew_contract_or_loop_guarded(
        plain_task,
        events=[{"kind": "block_loop_detected"}],
        board_meta=default_meta,
        force=True,
    ) == (False, "")

    # 4. Plain non-Crew card with no guarded events passes cleanly
    assert is_crew_contract_or_loop_guarded(plain_task, board_meta=default_meta) == (False, "")


def _fake_aux_response(content: str):
    from unittest.mock import MagicMock

    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _trip_transient_block_loop(conn, task_id: str) -> None:
    """Drive a ready task through two identical transient blocks so Kanban routes it to triage."""
    assert kb.block_task(conn, task_id, reason="first transient stall", kind="transient") is True
    assert kb.get_task(conn, task_id).status == "blocked"
    assert kb.unblock_task(conn, task_id) is True
    assert kb.block_task(conn, task_id, reason="second transient stall", kind="transient") is True
    routed = kb.get_task(conn, task_id)
    assert routed.status == "triage"
    kinds = {ev.kind for ev in kb.list_events(conn, task_id)}
    assert "block_loop_detected" in kinds


def test_auto_decompose_tick_skips_crew_board_and_preserves_per_tick_quota(kanban_home, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    from gateway import kanban_watchers_dispatcher as kwd
    from hermes_cli import kanban_db_connect as kbc

    kb.create_board("crew")
    with kbc.connect_closing(board="crew") as crew_conn:
        crew_ids = [
            kb.create_task(
                crew_conn,
                title=f"crew card {i}",
                body="Role: worker\nVerify: independent\nGOAL: keep intact\nDone when: rc=0\n",
                triage=True,
            )
            for i in range(5)
        ]

    with kbc.connect_closing(board="default") as def_conn:
        # Also place a guarded Crew-event task and a loop-escalated task ahead of the plain task
        guarded_event_tid = kb.create_task(
            def_conn,
            title="crew provenance task",
            body="plain body with crew event",
            triage=True,
        )
        kb._append_event(def_conn, guarded_event_tid, "crew_decision", {"decision": "open"})
        def_conn.commit()

        loop_tid = kb.create_task(def_conn, title="flaky worker task", assignee="coder")
        _trip_transient_block_loop(def_conn, loop_tid)

        plain_tid = kb.create_task(
            def_conn,
            title="plain user triage idea",
            body="Goal: add export flag\nDone when: CLI test passes\n",
            triage=True,
        )

    llm_reply = json.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Add export flag",
        "body": "**Goal**\nAdd export flag.",
        "assignee": "coder",
    })
    mock_llm = MagicMock(return_value=_fake_aux_response(llm_reply))
    fake_profiles = [
        SimpleNamespace(
            name="coder", is_default=True, description="writes code",
            description_auto=False, model="m", provider="p", skill_count=1,
        ),
    ]

    settings = kwd._DispatcherSettings(60.0, None, None, 2, 0, True, "coder", None)
    dispatcher = kwd._KanbanDispatcher(kb, settings)

    with (
        patch("agent.auxiliary_client.call_llm", mock_llm),
        patch("hermes_cli.profiles.list_profiles", return_value=fake_profiles),
        patch("hermes_cli.profiles.profile_exists", side_effect=lambda x: x == "coder"),
        patch("hermes_cli.profiles.get_active_profile_name", return_value="coder"),
    ):
        decomposed = dispatcher.auto_decompose_tick(auto_decompose_per_tick=1)

    assert decomposed == 1
    assert mock_llm.call_count == 1

    with kbc.connect_closing(board="crew") as crew_conn:
        for cid in crew_ids:
            assert kb.get_task(crew_conn, cid).status == "triage"

    with kbc.connect_closing(board="default") as def_conn:
        assert kb.get_task(def_conn, guarded_event_tid).status == "triage"
        assert kb.get_task(def_conn, loop_tid).status == "triage"
        assert kb.get_task(def_conn, plain_tid).status in {"todo", "ready"}


def test_watcher_tick_isolates_crew_board_from_auto_decompose_while_keeping_crew_tick(kanban_home):
    from unittest.mock import MagicMock, patch
    from gateway import kanban_watchers_dispatcher as kwd
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.plugins import get_plugin_manager

    kb.create_board("crew")
    with kbc.connect_closing(board="crew") as crew_conn:
        crew_tid = kb.create_task(
            crew_conn,
            title="crew triage card",
            body="Role: worker\nGOAL: owned by crew_coordinator\n",
            triage=True,
        )

    mgr = get_plugin_manager()
    saved_hooks = {k: list(v) for k, v in mgr._hooks.items()}
    tick_boards: list[str | None] = []
    mgr._hooks.setdefault("on_kanban_dispatch_tick", []).append(
        lambda **kw: tick_boards.append(kw.get("board"))
    )

    settings = kwd._DispatcherSettings(60.0, None, None, 2, 0, True, None, None)
    dispatcher = kwd._KanbanDispatcher(kb, settings)
    mock_llm = MagicMock()

    try:
        with patch("agent.auxiliary_client.call_llm", mock_llm):
            decomposed = dispatcher.auto_decompose_tick(auto_decompose_per_tick=3)
            dispatcher.tick_once()
    finally:
        mgr._hooks = saved_hooks

    assert decomposed == 0
    assert mock_llm.call_count == 0
    assert "crew" in tick_boards
    with kbc.connect_closing(board="crew") as crew_conn:
        assert kb.get_task(crew_conn, crew_tid).status == "triage"
