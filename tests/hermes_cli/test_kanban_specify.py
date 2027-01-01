"""Tests for the specifier module + `hermes kanban specify` CLI surface.

The auxiliary LLM client is mocked — these tests don't hit any network or
real provider. They exercise the prompt plumbing, response parsing, DB
writes, and CLI flag surface.
"""

from __future__ import annotations

import argparse
import json as jsonlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban as kanban_cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_specify as spec


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    """Build a minimal object shaped like an OpenAI chat.completions result.

    The specifier only reads ``resp.choices[0].message.content``, so we
    avoid importing the openai SDK and build the tree with MagicMock.
    """
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    """Patch call_llm at its source module — specify_task now routes through
    it (#35566) instead of building a raw client. Returns (patcher, mock) so
    callers can still assert on the call.
    """
    mock_fn = MagicMock(return_value=_fake_aux_response(content))
    return patch("agent.auxiliary_client.call_llm", mock_fn), mock_fn


# ---------------------------------------------------------------------------
# JSON extraction helpers
# ---------------------------------------------------------------------------





# ---------------------------------------------------------------------------
# specify_task (module-level entry point)
# ---------------------------------------------------------------------------

def test_specify_task_happy_path(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", triage=True)

    content = jsonlib.dumps({
        "title": "Refined rough",
        "body": "**Goal**\nA concrete goal.",
    })
    p, _ = _patch_aux_client(content)
    with p:
        outcome = spec.specify_task(tid, author="ace")

    assert outcome.ok is True
    assert outcome.task_id == tid
    assert outcome.new_title == "Refined rough"

    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    # Parent-free → recompute_ready promotes to ready.
    assert task.status == "ready"
    assert task.title == "Refined rough"
    assert "**Goal**" in (task.body or "")






# ---------------------------------------------------------------------------
# CLI wiring — argparse + _cmd_specify
# ---------------------------------------------------------------------------

def _run_cli(*argv: str) -> int:
    """Invoke the `hermes kanban …` argparse surface directly."""
    root = argparse.ArgumentParser()
    subp = root.add_subparsers(dest="cmd")
    kanban_cli.build_parser(subp)
    ns = root.parse_args(["kanban", *argv])
    return kanban_cli.kanban_command(ns)




def test_cli_specify_tenant_filter(kanban_home, capsys):
    with kbc.connect() as conn:
        outside = kb.create_task(conn, title="outside", triage=True)
        inside = kb.create_task(
            conn, title="inside", triage=True, tenant="proj-a",
        )

    content = jsonlib.dumps({"title": "spec", "body": "body"})
    p, _ = _patch_aux_client(content)
    with p:
        rc = _run_cli("specify", "--all", "--tenant", "proj-a", "--json")
    assert rc == 0
    lines = [
        jsonlib.loads(l)
        for l in capsys.readouterr().out.strip().splitlines()
        if l
    ]
    ids = {row["task_id"] for row in lines}
    assert ids == {inside}

    # The outside task stays in triage.
    with kbc.connect() as conn:
        assert kb.get_task(conn, outside).status == "triage"
        # The inside task was promoted.
        assert kb.get_task(conn, inside).status in {"todo", "ready"}


def test_specify_guards_crew_contracts_and_supports_cli_force_on_non_crew_loops(kanban_home, capsys):
    assert "Crew" in spec._SYSTEM_PROMPT
    assert "block_loop_detected" in spec._SYSTEM_PROMPT

    with kbc.connect() as conn:
        crew_sig_tid = kb.create_task(
            conn,
            title="crew contract",
            body="Verify: independent\nproof command: pytest -q\n",
            triage=True,
        )
        crew_ev_tid = kb.create_task(
            conn,
            title="crew event card",
            body="Goal: plain text\nDone when: confirmed\n",
            triage=True,
        )
        kb._append_event(conn, crew_ev_tid, "proof_confirm", {"by": "owner"})
        conn.commit()

        plain_tid = kb.create_task(
            conn,
            title="plain non-crew",
            body="Goal: add helper\nBudget: 25000\n",
            triage=True,
        )

        loop_tid = kb.create_task(conn, title="looped non-crew", assignee="coder")
        assert kb.block_task(conn, loop_tid, reason="err 1", kind="transient") is True
        assert kb.unblock_task(conn, loop_tid) is True
        assert kb.block_task(conn, loop_tid, reason="err 2", kind="transient") is True
        assert kb.get_task(conn, loop_tid).status == "triage"

    content = jsonlib.dumps({"title": "Specified task", "body": "**Goal**\nConcrete."})
    p, mock_llm = _patch_aux_client(content)
    with p:
        # Crew contract & proof_confirm cards refuse even with CLI --force
        assert _run_cli("specify", crew_sig_tid, "--force", "--json") == 1
        assert _run_cli("specify", crew_ev_tid, "--force", "--json") == 1
        assert mock_llm.call_count == 0

        # Plain Goal + Budget non-Crew card passes without --force
        out_plain = spec.specify_task(plain_tid, author="ace")
        assert out_plain.ok is True
        assert mock_llm.call_count == 1

        # Non-Crew block_loop_detected card refuses without --force, succeeds with --force
        assert _run_cli("specify", loop_tid, "--json") == 1
        assert mock_llm.call_count == 1

        assert _run_cli("specify", loop_tid, "--force", "--json") == 0
        assert mock_llm.call_count == 2

    with kbc.connect() as conn:
        assert kb.get_task(conn, crew_sig_tid).status == "triage"
        assert kb.get_task(conn, crew_ev_tid).status == "triage"
        assert kb.get_task(conn, plain_tid).status in {"todo", "ready"}
        assert kb.get_task(conn, loop_tid).status in {"todo", "ready"}


def test_specifier_reads_the_end_of_a_long_task(kanban_home):
    """#126698: acceptance criteria sit last. Past the limit both ends survive, with a marker between."""
    with kbc.connect() as conn:
        long = kb.create_task(conn, title="long", triage=True, body="GOAL" + "x" * 30_000 + "ACCEPTANCE")
        huge = kb.create_task(conn, title="huge", triage=True, body="GOAL" + "x" * 300_000 + "ACCEPTANCE")
    p, call = _patch_aux_client(jsonlib.dumps({"title": "t", "body": "b"}))
    with p:
        assert spec.specify_task(long, author="ace").ok and spec.specify_task(huge, author="ace").ok
    whole, cut = (c.kwargs["messages"][-1]["content"] for c in call.call_args_list)
    assert "GOAL" + "x" * 30_000 + "ACCEPTANCE" in whole
    assert "GOAL" in cut and "ACCEPTANCE" in cut and len(cut) < 110_000


def test_worker_context_is_whole_until_the_total_is_too_large(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", body="GOAL" + "x" * 30_000 + "ACCEPTANCE")
        kb.add_comment(conn, tid, "ace", "c" * 20_000 + "LAST")
        whole = kb.build_worker_context(conn, tid)
        for _ in range(5):
            kb.add_comment(conn, tid, "ace", "c" * 20_000 + "LAST")
        capped = kb.build_worker_context(conn, tid)
    assert "ACCEPTANCE" in whole and "cLAST" in whole and "truncated" not in whole
    from tools.kanban_tools import _handle_show
    shown = jsonlib.loads(_handle_show({"task_id": tid}))
    assert shown["task"]["body"].endswith("ACCEPTANCE") and "truncated" in shown["worker_context"]
    assert len(capped) < 100_000 and f'kanban_show(task_id="{tid}") has the full text' in capped


def test_extract_json_blob_survives_trailing_prose_with_braces():
    """Models append a diagnostics line after the object; first-``{``/last-``}`` slicing swallowed it
    and the whole specify call returned None."""
    raw = '```json\n{"title": "Fix login", "tags": ["auth"]}\n```\nDiagnostics: {tokens: 1200}'
    assert spec._extract_json_blob(raw) == {"title": "Fix login", "tags": ["auth"]}
    assert spec._extract_json_blob("nothing here {broken") is None
