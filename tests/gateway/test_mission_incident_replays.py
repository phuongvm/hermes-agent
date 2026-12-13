"""Offline incident replay suite for Dec 11 Bridge Mission Anchor & Phase Completion (Task 5.1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from hermes_cli import bridge_mission as bm
from hermes_cli import goals
from hermes_cli.bridge_correlations import (
    list_open_bridge_correlations,
    record_open_bridge_correlation,
)
from hermes_cli.goals import GoalManager, manager as goals_manager
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from persistence.conversation.messages import NewMessage
from persistence_assembly import close_stores_under
from tests.gateway.test_api_server_session_handoff import (
    ENABLED_CANONICAL_CFG,
    _auth_headers,
    _build_handoff_harness,
    _db,
    _valid_envelope,
    list_session_admissions,
)


def _append_human_turn(authority: Any, session_id: str, text: str) -> int:
    msg_id = authority.persistence.messages.append(
        session_id,
        NewMessage(role="user", content=text),
    )
    return int(msg_id)


class TestDec11MissionIncidentReplays:
    @pytest.mark.asyncio
    async def test_incident_a_two_phase_mission_continues_after_phase1_complete_with_zero_judge_calls(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Incident A (`b2cc20a0` <-> `local-6c87b65b`): Phase 1 COMPLETE REPLY renders Phase 2 continue directive and auto-armed goal skips judge."""
        goals._DB_CACHE.clear()
        app, _adapter, authority, _store, _owner, desktop_sid = await _build_handoff_harness(
            tmp_path, monkeypatch, config_data=ENABLED_CANONICAL_CFG
        )
        profile_dir = Path(authority.persistence.scope.profile_dir)
        commander_prompt = (
            "PRs and issues to antigravity to independent review, then you share your analysis "
            "with antigravity to evaluate and provide the verdict to me."
        )

        try:
            origin_db_id = _append_human_turn(authority, desktop_sid, commander_prompt)

            # Outbound Phase 1 REQUEST correlation (read_only_default, OPERATIONAL_TASK, no /goal set manually)
            record_open_bridge_correlation(
                desktop_sid,
                "corr-b8e2ba599634",
                hermes_home=profile_dir,
                target_node="agent4070",
                target_session="b2cc20a0-1111-4444-8888-6c87b65b0001",
                summary="Phase 1 of 2: blind PR review",
                safety_mode="read_only_default",
                workflow_round=1,
                max_rounds=3,
                commander_objective="Paraphrased phase 1 review request",
                scope_tier="OPERATIONAL_TASK",
                mission_phase_index=1,
                mission_phases_total=2,
                mission_phase_label="Independent PR review",
            )

            # Post-turn GoalManager load auto-arms 2-phase mission goal and parks WAIT on corr-b8e2ba599634
            tok = set_hermes_home_override(str(profile_dir))
            try:
                mgr = GoalManager(session_id=desktop_sid, default_max_turns=15)
                assert mgr.state is not None
                assert mgr.state.status == "active"
                assert mgr.state.goal == commander_prompt
                d_park = mgr.evaluate_after_turn("Dispatched Phase 1 REQUEST corr-b8e2ba599634.")
                assert d_park["verdict"] == "wait"
                assert mgr.is_waiting() is True
            finally:
                reset_hermes_home_override(tok)

            # Peer REPLY arrives on loopback 127.0.0.1:0 under sender label "Phuong / Antigravity (agent4070)"
            phase1_reply = _valid_envelope(
                idempotency_key="idem-inc-a-p1",
                correlation_id="corr-b8e2ba599634",
                intent="REPLY",
                hop_count=2,
                summary="Phase 1 independent review complete",
                body=(
                    "## 1. Task Outcome\nCOMPLETE (Phase 1 of 2)\n\n"
                    "## 2. Findings and Evidence\nReviewed PR #42 and issue #19.\n\n"
                    "## 3. Formal Eligibility / Verdict\nAPPROVED"
                ),
            )
            async with TestClient(TestServer(app, host="127.0.0.1", port=0)) as client:
                resp = await client.post(
                    f"/api/sessions/{desktop_sid}/handoff",
                    json=phase1_reply,
                    headers=_auth_headers(),
                )
                assert resp.status == 202
                body = await resp.json()
                assert body["correlation_closed"] is True
                assert body["replayed"] is False

            rows = list_session_admissions(_db(authority), session_id=desktop_sid, pending_only=False)
            assert len(rows) == 1
            rendered = rows[0]["payload"]["text"]

            # Subordinate authority + correlation-scoped closure + Phase 2 autonomous continuation command
            assert "Authority: PEER_AGENT — subordinate to the local Human Principal" in rendered
            assert "Correlation-Status: CLOSED (corr-b8e2ba599634 — do NOT reply on or reuse corr-b8e2ba599634)" in rendered
            assert "Mission-Status:" in rendered
            assert "2:Phase 2" in rendered
            assert "notify_antigravity.py" in rendered
            assert "--intent REQUEST --hop 1 --phases-total 2 --phase-index 2" in rendered
            assert f"Original-Commander-Objective: {commander_prompt}" in rendered
            assert "Do NOT send or echo a message back" not in rendered

            mv = bm.view(desktop_sid, hermes_home=profile_dir)
            assert mv is not None
            assert mv.origin_message_db_id == origin_db_id
            assert mv.next_pending() == (2, "Phase 2")

            # If Hermes turn ends before opening Phase 2 REQUEST, GoalManager continues with ZERO judge calls
            judge_calls = [0]

            def _forbidden_judge(*args: Any, **kwargs: Any) -> Any:
                judge_calls[0] += 1
                raise AssertionError("judge_goal must not be called while Phase 2 is pending")

            tok2 = set_hermes_home_override(str(profile_dir))
            try:
                mgr_after = GoalManager(session_id=desktop_sid, default_max_turns=15)
                assert mgr_after.is_waiting() is False
                monkeypatch.setattr(goals_manager, "judge_goal", _forbidden_judge)
                d_cont = mgr_after.evaluate_after_turn("Prepared Hermes analysis; ready for Phase 2.")
                assert judge_calls[0] == 0
                assert d_cont["status"] == "active"
                assert d_cont["should_continue"] is True
                assert (d_cont["continuation_prompt"] or "").startswith(
                    "[Continuing toward your standing goal]\n"
                )
                assert "Phase 2" in (d_cont["continuation_prompt"] or "")
            finally:
                reset_hermes_home_override(tok2)
        finally:
            goals._DB_CACHE.clear()
            close_stores_under(tmp_path)

    @pytest.mark.asyncio
    async def test_incident_b_budget_exhaustion_blocks_four_fresh_correlations_and_pauses_goal(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Incident B (`5b450afa` <-> `local-0ad9c608`, B4): 3/3 mission rounds exhaust budget; 4 fresh corr-* fail closed and goal pauses."""
        goals._DB_CACHE.clear()
        app, _adapter, authority, _store, _owner, desktop_sid = await _build_handoff_harness(
            tmp_path, monkeypatch, config_data=ENABLED_CANONICAL_CFG
        )
        profile_dir = Path(authority.persistence.scope.profile_dir)

        try:
            _append_human_turn(authority, desktop_sid, "Fix bug in worktree and pass peer review")
            tok = set_hermes_home_override(str(profile_dir))
            try:
                mgr = GoalManager(session_id=desktop_sid, default_max_turns=30)
                mgr.set("Fix bug in worktree and pass peer review")
            finally:
                reset_hermes_home_override(tok)

            async with TestClient(TestServer(app, host="127.0.0.1", port=0)) as client:
                # Rounds 1..3 use distinct correlation IDs with workflow_round=1
                for r in range(1, 4):
                    cid = f"corr-inc-b-r{r}"
                    record_open_bridge_correlation(
                        desktop_sid,
                        cid,
                        hermes_home=profile_dir,
                        safety_mode="worktree_auto_iterate",
                        workflow_round=1,
                        max_rounds=3,
                        scope_tier="BUGFIX_TRACK_B",
                        mission_phase_index=1,
                        mission_phases_total=1,
                    )
                    resp = await client.post(
                        f"/api/sessions/{desktop_sid}/handoff",
                        json=_valid_envelope(
                            idempotency_key=f"idem-inc-b-r{r}",
                            correlation_id=cid,
                            intent="REPLY",
                            hop_count=2,
                            safety_mode="worktree_auto_iterate",
                            workflow_round=1,
                            max_rounds=3,
                            body="Task Outcome: COMPLETE\nVerdict: CHANGES_REQUESTED\nStill failing test.",
                        ),
                        headers=_auth_headers(),
                    )
                    assert resp.status == 202

            # 3rd reply exhausted 3/3 mission rounds -> escalation rendered!
            rows = list_session_admissions(_db(authority), session_id=desktop_sid, pending_only=False)
            assert len(rows) == 3
            third_rendered = rows[2]["payload"]["text"]
            assert "STOP auto-iterating" in third_rendered
            assert "concise blocker summary" in third_rendered
            assert "rounds=3/3" in third_rendered

            mv = bm.view(desktop_sid, hermes_home=profile_dir)
            assert mv is not None
            assert mv.status == "budget_exhausted"
            assert mv.rounds_used == 3

            # 4 fresh correlation IDs minted after 3/3 all fail closed with mission_round_budget_exhausted
            for extra_cid in ("corr-55f1", "corr-0951", "corr-ea6e", "corr-db95"):
                with pytest.raises(bm.MissionError) as exc_info:
                    bm.bind_request(
                        desktop_sid,
                        extra_cid,
                        phase_index=1,
                        workflow_round=1,
                        hermes_home=profile_dir,
                    )
                assert exc_info.value.code == "mission_round_budget_exhausted"

            # GoalManager pauses with awaiting_principal_input: (0 judge calls)
            tok2 = set_hermes_home_override(str(profile_dir))
            try:
                mgr_exhausted = GoalManager(session_id=desktop_sid)
                with patch(
                    "hermes_cli.goals.manager.judge_goal",
                    side_effect=AssertionError("judge_goal must not run when mission is budget_exhausted"),
                ):
                    d_pause = mgr_exhausted.evaluate_after_turn("Escalating blocker summary to Commander.")
                assert d_pause["status"] == "paused"
                assert d_pause["should_continue"] is False
                assert mgr_exhausted.state is not None
                assert (mgr_exhausted.state.paused_reason or "").startswith("awaiting_principal_input:")
            finally:
                reset_hermes_home_override(tok2)
        finally:
            goals._DB_CACHE.clear()
            close_stores_under(tmp_path)

    @pytest.mark.asyncio
    async def test_incident_b_dead_goal_blocked_approval_auto_resumes_on_human_confirmed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Incident B (`5b450afa` <-> `local-0ad9c608`, B2/B3): judge `blocked` parks non-terminally and human `confirmed` auto-resumes."""
        goals._DB_CACHE.clear()
        _app, _adapter, authority, _store, _owner, desktop_sid = await _build_handoff_harness(
            tmp_path, monkeypatch, config_data=ENABLED_CANONICAL_CFG
        )
        profile_dir = Path(authority.persistence.scope.profile_dir)

        try:
            _append_human_turn(authority, desktop_sid, "Build and verify fix in isolated worktree")
            tok = set_hermes_home_override(str(profile_dir))
            try:
                mgr = GoalManager(session_id=desktop_sid, default_max_turns=234)
                mgr.set("Build and verify fix in isolated worktree")
                record_open_bridge_correlation(
                    desktop_sid,
                    "corr-inc-b-approval",
                    hermes_home=profile_dir,
                    summary="Round 1 advisory",
                )
                # Close correlation so evaluate_after_turn reaches judge_goal -> blocked
                from hermes_cli.bridge_correlations import resolve_bridge_correlation

                resolve_bridge_correlation(desktop_sid, "corr-inc-b-approval", hermes_home=profile_dir)
                record_open_bridge_correlation(
                    desktop_sid,
                    "corr-inc-b-live",
                    hermes_home=profile_dir,
                    summary="Open ticket preserved across blocked",
                )
                # Directly test judge blocked transition via mocked empty open check for the judge turn
                with (
                    patch("hermes_cli.bridge_correlations.list_open_bridge_correlations", return_value=[]),
                    patch(
                        "hermes_cli.goals.manager.judge_goal",
                        return_value=(
                            "blocked",
                            "needs user approval to create a worktree",
                            False,
                            None,
                            False,
                        ),
                    ),
                ):
                    d_blocked = mgr.evaluate_after_turn("Awaiting Commander approval for worktree.")
                assert d_blocked["status"] == "paused"
                assert mgr.state is not None
                assert mgr.state.status == "paused"
                assert (mgr.state.paused_reason or "").startswith("awaiting_principal_input:")
                assert mgr.state.turns_used == 1
            finally:
                reset_hermes_home_override(tok)

            # Open correlation was NOT dismissed!
            assert len(list_open_bridge_correlations(desktop_sid, hermes_home=profile_dir)) == 1

            # Commander sends "confirmed" -> next GoalManager load auto-resumes to active!
            _append_human_turn(authority, desktop_sid, "confirmed")
            tok2 = set_hermes_home_override(str(profile_dir))
            try:
                mgr_resumed = GoalManager(session_id=desktop_sid)
                assert mgr_resumed.state is not None
                assert mgr_resumed.state.status == "active"
                assert mgr_resumed.state.paused_reason is None
                assert mgr_resumed.state.turns_used == 1
            finally:
                reset_hermes_home_override(tok2)
        finally:
            goals._DB_CACHE.clear()
            close_stores_under(tmp_path)

    @pytest.mark.asyncio
    async def test_rereview_loop_and_replay_after_revision_bump(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Task 5.1: phases_total=1 COMPLETE + CHANGES_REQUESTED re-opens phase 1 for round 2, and retried REPLY after revision bump replays byte-identically."""
        goals._DB_CACHE.clear()
        app, _adapter, authority, _store, _owner, desktop_sid = await _build_handoff_harness(
            tmp_path, monkeypatch, config_data=ENABLED_CANONICAL_CFG
        )
        profile_dir = Path(authority.persistence.scope.profile_dir)

        try:
            _append_human_turn(authority, desktop_sid, "Implement Track B fix with peer code review")
            record_open_bridge_correlation(
                desktop_sid,
                "corr-rerev-1",
                hermes_home=profile_dir,
                safety_mode="worktree_auto_iterate",
                workflow_round=1,
                max_rounds=3,
                scope_tier="BUGFIX_TRACK_B",
                mission_phase_index=1,
                mission_phases_total=1,
            )

            r1_reply = _valid_envelope(
                idempotency_key="idem-rerev-1",
                correlation_id="corr-rerev-1",
                intent="REPLY",
                hop_count=2,
                safety_mode="worktree_auto_iterate",
                workflow_round=1,
                max_rounds=3,
                summary="Round 1 review: 1 finding",
                body="Task Outcome: COMPLETE\nVerdict: CHANGES_REQUESTED\nAdd missing test.",
            )

            async with TestClient(TestServer(app, host="127.0.0.1", port=0)) as client:
                resp1 = await client.post(
                    f"/api/sessions/{desktop_sid}/handoff",
                    json=r1_reply,
                    headers=_auth_headers(),
                )
                assert resp1.status == 202
                b1 = await resp1.json()
                assert b1["replayed"] is False

                # Phase 1 remains pending and mission remains active under budget (1/3)
                mv1 = bm.view(desktop_sid, hermes_home=profile_dir)
                assert mv1 is not None
                assert mv1.status == "active"
                assert mv1.next_pending() == (1, "Phase 1")
                assert mv1.rounds_used == 1

                rows_before = list_session_admissions(_db(authority), session_id=desktop_sid, pending_only=False)
                first_payload_text = rows_before[0]["payload"]["text"]

                # Round 2 REQUEST passes the gate and binds to phase 1, bumping rounds_used to 2 and revision
                mv2 = bm.bind_request(
                    desktop_sid,
                    "corr-rerev-2",
                    phase_index=1,
                    workflow_round=2,
                    hermes_home=profile_dir,
                )
                assert mv2.rounds_used == 2
                assert mv2.revision > mv1.revision
                assert mv2.status == "active"

                # Retried Round 1 REPLY after revision bump -> HTTP 202 replayed: true with byte-identical payload!
                resp_retry = await client.post(
                    f"/api/sessions/{desktop_sid}/handoff",
                    json=r1_reply,
                    headers=_auth_headers(),
                )
                assert resp_retry.status == 202
                b_retry = await resp_retry.json()
                assert b_retry["replayed"] is True
                assert b_retry["admission_id"] == b1["admission_id"]

                rows_after = list_session_admissions(_db(authority), session_id=desktop_sid, pending_only=False)
                assert len(rows_after) == 1
                assert rows_after[0]["payload"]["text"] == first_payload_text
        finally:
            goals._DB_CACHE.clear()
            close_stores_under(tmp_path)
