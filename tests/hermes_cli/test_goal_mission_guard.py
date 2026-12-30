"""TDD tests for GoalManager non-terminal approval wait, mission auto-arm, and pending-phase judge guard (Tasks 3.1–3.3)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from hermes_cli import bridge_mission as bm
from hermes_cli import goals
from hermes_cli.bridge_correlations import (
    list_open_bridge_correlations,
    record_open_bridge_correlation,
    resolve_bridge_correlation,
)
from hermes_cli.goals import GoalManager, manager as goals_manager, migrate_goal_to_session
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import close_stores_under


@pytest.fixture
def isolated_hermes_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    goals._DB_CACHE.clear()
    yield home
    goals._DB_CACHE.clear()
    close_stores_under(tmp_path)


def _ensure_session_and_append_user(
    session_id: str,
    content: str,
    *,
    display_kind: str | None = None,
    display_metadata: dict[str, Any] | None = None,
) -> int:
    db = goals._get_session_db()
    assert db is not None
    if db.sessions.get(session_id) is None:
        db.sessions.create(NewSession(session_id=session_id, source="desktop"))
    msg_id = db.messages.append(
        session_id,
        NewMessage(
            role="user",
            content=content,
            display_kind=display_kind,
            display_metadata=display_metadata,
        ),
    )
    return int(msg_id)


class TestNonTerminalApprovalWaitAndAutoResume:
    def test_blocked_verdict_pauses_awaiting_principal_without_dismissing_correlations_or_clearing(
        self,
        isolated_hermes_home: Path,
    ) -> None:
        sid = "local-blocked-approval-1"
        _ensure_session_and_append_user(sid, "Refactor module and verify in worktree")
        mgr = GoalManager(session_id=sid, default_max_turns=20)
        mgr.set("Refactor module and verify in worktree")

        # Turn 1 burns 1 turn
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("continue", "inspecting files", False, None, False),
        ):
            d1 = mgr.evaluate_after_turn("Inspected target files.", turn_had_tool_calls=True)
        assert d1["status"] == "active"
        assert mgr.state is not None
        assert mgr.state.turns_used == 1

        # Turn 2 judge returns blocked (approval checkpoint) while a correlation is tracked
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("blocked", "needs user approval to create a worktree", False, None, False),
        ):
            d2 = mgr.evaluate_after_turn(
                "Ready to create worktree; awaiting Commander confirmation.",
                turn_had_tool_calls=True,
            )

        # Open a correlation right alongside or before reload to verify zero dismissal on blocked/resume
        record_open_bridge_correlation(
            sid,
            "corr-keep-open-1",
            hermes_home=isolated_hermes_home,
            summary="Advisory pre-check",
        )
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("blocked", "needs user approval to create a worktree", False, None, False),
        ):
            # Re-verify blocked path never dismisses correlations
            mgr._pause_awaiting_principal("needs user approval to create a worktree", verdict="blocked")

        assert d2["verdict"] == "blocked"
        assert d2["status"] == "paused"
        assert d2["should_continue"] is False
        assert mgr.state.status == "paused"
        assert mgr.state.status != "cleared"
        assert (mgr.state.paused_reason or "").startswith("awaiting_principal_input:")
        assert mgr.state.turns_used == 2
        assert len(list_open_bridge_correlations(sid, hermes_home=isolated_hermes_home)) == 1

    def test_human_confirmed_auto_resumes_approval_pause_while_machine_messages_do_not(
        self,
        isolated_hermes_home: Path,
    ) -> None:
        sid = "local-auto-resume-1"
        _ensure_session_and_append_user(sid, "Ship feature after worktree approval")
        mgr = GoalManager(session_id=sid, default_max_turns=25)
        mgr.set("Ship feature after worktree approval")

        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("blocked", "needs user approval to create a worktree", False, None, False),
        ):
            mgr.evaluate_after_turn("Awaiting worktree approval.", turn_had_tool_calls=True)

        assert mgr.state is not None
        assert mgr.state.status == "paused"
        assert (mgr.state.paused_reason or "").startswith("awaiting_principal_input:")
        assert mgr.state.turns_used == 1

        record_open_bridge_correlation(
            sid,
            "corr-survives-resume",
            hermes_home=isolated_hermes_home,
            summary="Open bridge ticket",
        )

        # 1. Machine-origin messages (bridge handoff, continuation, internal_notification) MUST NOT resume
        _ensure_session_and_append_user(
            sid,
            "[HERMES <-> ANTIGRAVITY SESSION BRIDGE HANDOFF]\nIntent: FYI",
        )
        _ensure_session_and_append_user(
            sid,
            "[Continuing toward your standing goal]\nGoal: Ship feature",
        )
        _ensure_session_and_append_user(
            sid,
            "confirmed",
            display_kind="internal_notification",
        )
        mgr_still_paused = GoalManager(session_id=sid)
        assert mgr_still_paused.state is not None
        assert mgr_still_paused.state.status == "paused"
        assert (mgr_still_paused.state.paused_reason or "").startswith("awaiting_principal_input:")

        # 2. Commander human-principal message "confirmed" auto-resumes without resetting budget or correlations
        _ensure_session_and_append_user(sid, "confirmed")
        mgr_resumed = GoalManager(session_id=sid)
        assert mgr_resumed.state is not None
        assert mgr_resumed.state.status == "active"
        assert mgr_resumed.state.paused_reason is None
        assert mgr_resumed.state.turns_used == 1  # budget NOT reset!
        assert len(list_open_bridge_correlations(sid, hermes_home=isolated_hermes_home)) == 1

        # Resolve open correlation and verify post-turn evaluation runs normally on that turn
        resolve_bridge_correlation(sid, "corr-survives-resume", hermes_home=isolated_hermes_home)
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("continue", "worktree approved, implementing", False, None, False),
        ):
            d_after = mgr_resumed.evaluate_after_turn("Created worktree.", turn_had_tool_calls=True)
        assert d_after["status"] == "active"
        assert d_after["should_continue"] is True
        assert mgr_resumed.state.turns_used == 2

    def test_manual_goal_resume_still_works_on_awaiting_principal_pause(
        self,
        isolated_hermes_home: Path,
    ) -> None:
        sid = "local-manual-resume-1"
        _ensure_session_and_append_user(sid, "Deploy preview")
        mgr = GoalManager(session_id=sid)
        mgr.set("Deploy preview")
        with patch(
            "hermes_cli.goals.manager.judge_goal",
            return_value=("blocked", "awaiting credentials", False, None, False),
        ):
            mgr.evaluate_after_turn("Blocked on credentials.", turn_had_tool_calls=True)
        assert mgr.state is not None and mgr.state.status == "paused"

        resumed = mgr.resume()
        assert resumed is not None
        assert resumed.status == "active"
        assert resumed.paused_reason is None


class TestMissionGoalAutoArmAndPendingPhaseGuard:
    def test_two_phase_mission_auto_arms_goal_skips_judge_while_pending_and_resumes_judge_when_complete(
        self,
        isolated_hermes_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 1. Single-phase mission (phases_total=1) does NOT auto-arm a goal
        sid_1p = "local-1phase-no-goal"
        _ensure_session_and_append_user(sid_1p, "Single-step review")
        record_open_bridge_correlation(
            sid_1p,
            "corr-1p",
            hermes_home=isolated_hermes_home,
            scope_tier="OPERATIONAL_TASK",
            mission_phase_index=1,
            mission_phases_total=1,
        )
        mgr_1p = GoalManager(session_id=sid_1p)
        assert mgr_1p.state is None

        # 2. Two-phase mission auto-arms an active goal linked to mission_id
        sid = "local-2phase-auto-arm"
        objective = "PRs to antigravity for blind review, then share Hermes analysis for final verdict."
        _ensure_session_and_append_user(sid, objective)
        record_open_bridge_correlation(
            sid,
            "corr-2p-1",
            hermes_home=isolated_hermes_home,
            scope_tier="OPERATIONAL_TASK",
            mission_phase_index=1,
            mission_phases_total=2,
            mission_phase_label="Blind PR review",
        )

        mgr = GoalManager(session_id=sid, default_max_turns=15)
        assert mgr.state is not None
        assert mgr.state.status == "active"
        assert mgr.state.goal == objective
        assert mgr.state.subgoals == ["Blind PR review", "Phase 2"]
        mv = bm.view(sid, hermes_home=isolated_hermes_home)
        assert mv is not None
        assert mgr.state.mission_id == mv.mission_id

        # Simulate Phase 1 correlation closed COMPLETE; Phase 2 remains pending, no open bridge correlation
        resolve_bridge_correlation(sid, "corr-2p-1", hermes_home=isolated_hermes_home, resolution="admitted_reply")
        bm.record_reply(
            sid,
            "corr-2p-1",
            body="Task Outcome: COMPLETE (Phase 1 of 2)\nVerdict: APPROVED",
            idempotency_key="idem-2p-1",
            hermes_home=isolated_hermes_home,
        )
        bm.confirm_reply(
            sid,
            "corr-2p-1",
            idempotency_key="idem-2p-1",
            hermes_home=isolated_hermes_home,
        )

        judge_calls = [0]

        def _counted_judge(*args: Any, **kwargs: Any) -> tuple[str, str, bool, None, bool]:
            judge_calls[0] += 1
            return ("done", "all phases complete and reported to Commander", False, None, False)

        monkeypatch.setattr(goals_manager, "judge_goal", _counted_judge)

        # Evaluate while Phase 2 is pending -> ZERO judge calls, done impossible, names Phase 2
        d_pending = mgr.evaluate_after_turn(
            "Phase 1 review received.",
            turn_had_tool_calls=False,
        )
        assert judge_calls[0] == 0
        assert d_pending["status"] == "active"
        assert d_pending["status"] != "done"
        assert d_pending["should_continue"] is True
        prompt = d_pending["continuation_prompt"] or ""
        assert prompt.startswith("[Continuing toward your standing goal]\n")
        assert "Phase 2" in prompt

        # Now Phase 2 REQUEST is dispatched and closed COMPLETE
        record_open_bridge_correlation(
            sid,
            "corr-2p-2",
            hermes_home=isolated_hermes_home,
            scope_tier="OPERATIONAL_TASK",
            mission_phase_index=2,
            mission_phases_total=2,
            mission_phase_label="Final verdict",
        )
        resolve_bridge_correlation(sid, "corr-2p-2", hermes_home=isolated_hermes_home, resolution="admitted_reply")
        bm.reconcile(sid, principal_lookup=None, hermes_home=isolated_hermes_home)
        bm.record_reply(
            sid,
            "corr-2p-2",
            body="Task Outcome: COMPLETE (Phase 2 of 2)\nVerdict: APPROVED",
            idempotency_key="idem-2p-2",
            hermes_home=isolated_hermes_home,
        )
        mv_done = bm.confirm_reply(
            sid,
            "corr-2p-2",
            idempotency_key="idem-2p-2",
            hermes_home=isolated_hermes_home,
        )
        assert mv_done is not None and mv_done.is_complete() is True

        # Completed mission returns control to judge_goal
        d_final = mgr.evaluate_after_turn("Final verdict delivered to Commander.", turn_had_tool_calls=False)
        assert judge_calls[0] == 1
        assert d_final["status"] == "done"

    def test_three_stagnant_pending_phase_turns_pause_awaiting_principal_input(
        self,
        isolated_hermes_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sid = "local-2phase-stagnant"
        _ensure_session_and_append_user(sid, "Two-phase audit")
        record_open_bridge_correlation(
            sid,
            "corr-stag-1",
            hermes_home=isolated_hermes_home,
            scope_tier="OPERATIONAL_TASK",
            mission_phase_index=1,
            mission_phases_total=2,
            mission_phase_label="Initial scan",
        )
        mgr = GoalManager(session_id=sid, default_max_turns=20)
        resolve_bridge_correlation(sid, "corr-stag-1", hermes_home=isolated_hermes_home)
        bm.record_reply(
            sid,
            "corr-stag-1",
            body="Task Outcome: COMPLETE\nVerdict: APPROVED",
            idempotency_key="idem-stag-1",
            hermes_home=isolated_hermes_home,
        )
        bm.confirm_reply(sid, "corr-stag-1", idempotency_key="idem-stag-1", hermes_home=isolated_hermes_home)

        monkeypatch.setattr(
            goals_manager,
            "judge_goal",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("judge_goal must not run while pending")),
        )

        d1 = mgr.evaluate_after_turn("Turn 1 without new REQUEST.")
        assert d1["should_continue"] is True
        d2 = mgr.evaluate_after_turn("Turn 2 without new REQUEST.")
        assert d2["should_continue"] is True
        d3 = mgr.evaluate_after_turn("Turn 3 without new REQUEST.")
        assert d3["should_continue"] is False
        assert d3["status"] == "paused"
        assert mgr.state is not None
        assert mgr.state.status == "paused"
        assert (mgr.state.paused_reason or "").startswith("awaiting_principal_input:")
        assert "Phase 2" in (mgr.state.paused_reason or "")

    def test_live_incident_blocked_after_mid_mission_human_approval_pauses_goal_on_turn_1_and_resumes_only_after_newer_principal(
        self,
        isolated_hermes_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import sqlite3

        sid = "local-53c4c8e5b21c27a37be8356b65c0b838ee62b011f45934385de431ea515b162e"

        def _append_at_exact_id(
            target_id: int,
            content: str,
            *,
            display_kind: str | None = None,
            display_metadata: dict[str, Any] | None = None,
        ) -> int:
            db = goals._get_session_db()
            assert db is not None
            if db.sessions.get(sid) is None:
                db.sessions.create(NewSession(session_id=sid, source="desktop"))
            state_db_path = isolated_hermes_home / "state.db"
            with sqlite3.connect(state_db_path) as conn:
                has_seq = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
                ).fetchone()
                if has_seq:
                    conn.execute(
                        "INSERT OR REPLACE INTO sqlite_sequence(name, seq) VALUES ('messages', ?)",
                        (target_id - 1,),
                    )
                    conn.commit()
            actual_id = _ensure_session_and_append_user(
                sid,
                content,
                display_kind=display_kind,
                display_metadata=display_metadata,
            )
            if actual_id != target_id:
                with sqlite3.connect(state_db_path) as conn:
                    conn.execute("UPDATE messages SET id = ? WHERE id = ?", (target_id, actual_id))
                    conn.commit()
                actual_id = target_id
            return actual_id

        # 1. Origin human-principal message 814947 anchors 3-phase Track A mission & auto-arms standing goal
        origin_id = _append_at_exact_id(
            814947,
            "Investigate and fix bridge defects across 3 phases (Explore -> Propose -> Apply & Verify).",
        )
        assert origin_id == 814947
        record_open_bridge_correlation(
            sid,
            "corr-e745de0e29eb",
            hermes_home=isolated_hermes_home,
            scope_tier="ARCHITECTURE_OPENSPEC_TRACK_A",
            mission_phase_index=1,
            mission_phases_total=3,
            mission_phase_label="Exploration",
        )
        mgr = GoalManager(session_id=sid, default_max_turns=20)
        assert mgr.state is not None
        assert mgr.state.status == "active"

        # Close Phase 1 and Phase 2
        resolve_bridge_correlation(sid, "corr-e745de0e29eb", hermes_home=isolated_hermes_home)
        bm.record_reply(
            sid,
            "corr-e745de0e29eb",
            body="(1) Task outcome: COMPLETE\n(3) Formal eligibility/verdict: APPROVED",
            idempotency_key="idem-p1",
            hermes_home=isolated_hermes_home,
        )
        bm.confirm_reply(sid, "corr-e745de0e29eb", idempotency_key="idem-p1", hermes_home=isolated_hermes_home)

        record_open_bridge_correlation(
            sid,
            "corr-6e4b5fa0cef1",
            hermes_home=isolated_hermes_home,
            scope_tier="ARCHITECTURE_OPENSPEC_TRACK_A",
            mission_phase_index=2,
            mission_phases_total=3,
            mission_phase_label="Proposal confirmation",
        )
        resolve_bridge_correlation(sid, "corr-6e4b5fa0cef1", hermes_home=isolated_hermes_home)
        bm.reconcile(sid, principal_lookup=mgr._principal_lookup, hermes_home=isolated_hermes_home)
        bm.record_reply(
            sid,
            "corr-6e4b5fa0cef1",
            body="(1) Task outcome: COMPLETE\n(3) Formal eligibility/verdict: APPROVED",
            idempotency_key="idem-p2",
            hermes_home=isolated_hermes_home,
        )
        bm.confirm_reply(sid, "corr-6e4b5fa0cef1", idempotency_key="idem-p2", hermes_home=isolated_hermes_home)

        # 2. Mid-mission human approval message 816284 arrives before Phase 3 BLOCKED reply
        mid_id = _append_at_exact_id(
            816284,
            "Approved, proceed with Apply via /openspec-apply-change.",
        )
        assert mid_id == 816284

        record_open_bridge_correlation(
            sid,
            "corr-ac126f0d3bc1",
            hermes_home=isolated_hermes_home,
            scope_tier="ARCHITECTURE_OPENSPEC_TRACK_A",
            mission_phase_index=3,
            mission_phases_total=3,
            mission_phase_label="Phase 3",
        )
        # Live admission runs reconcile() prior to record_reply/confirm_reply, advancing principal_gate_db_id to 816284
        bm.reconcile(sid, principal_lookup=mgr._principal_lookup, hermes_home=isolated_hermes_home)

        # 3. Inbound REPLY message 816455 arrives with BLOCKED + NOT_ELIGIBLE
        reply_id = _append_at_exact_id(
            816455,
            "[HERMES <-> ANTIGRAVITY SESSION BRIDGE HANDOFF]\n"
            "Intent: REPLY\n\n"
            "(1) Task outcome: BLOCKED\n\n"
            "(2) Findings: Missing deadline propagation seam in Hermes Core.\n\n"
            "(3) Formal eligibility/verdict: NOT_ELIGIBLE",
        )
        assert reply_id == 816455
        resolve_bridge_correlation(sid, "corr-ac126f0d3bc1", hermes_home=isolated_hermes_home)
        bm.record_reply(
            sid,
            "corr-ac126f0d3bc1",
            body="(1) Task outcome: BLOCKED\n(3) Formal eligibility/verdict: NOT_ELIGIBLE",
            idempotency_key="idem-ac126f0d3bc1",
            hermes_home=isolated_hermes_home,
        )
        mv_blocked = bm.confirm_reply(
            sid,
            "corr-ac126f0d3bc1",
            idempotency_key="idem-ac126f0d3bc1",
            hermes_home=isolated_hermes_home,
        )
        assert mv_blocked is not None
        assert mv_blocked.status == "awaiting_principal"
        assert mv_blocked.origin_message_db_id == 814947

        # 4. Turn-1 evaluate_after_turn MUST pause immediately: 0 judge_goal calls, 0 continuation turns
        judge_calls = [0]

        def _forbid_judge(*args: Any, **kwargs: Any) -> Any:
            judge_calls[0] += 1
            raise AssertionError("judge_goal must not be called when mission enters awaiting_principal")

        monkeypatch.setattr(goals_manager, "judge_goal", _forbid_judge)

        d1 = mgr.evaluate_after_turn(
            "BLOCKED — Antigravity confirmed missing deadline seam; awaiting Commander option A, B, or C.",
            turn_had_tool_calls=False,
        )
        assert judge_calls[0] == 0
        assert d1["should_continue"] is False
        assert d1["status"] == "paused"
        assert d1["verdict"] == "blocked"
        assert d1["continuation_prompt"] is None
        assert mgr.state is not None
        assert mgr.state.status == "paused"
        assert mgr.state.turns_used == 1
        assert mgr.state.consecutive_stagnant_turns == 0
        assert mgr.state.paused_at_principal_db_id == 816284
        assert (mgr.state.paused_reason or "").startswith("awaiting_principal_input:")

        # 5. Machine-origin notifications (816472) and existing human msg 816284 MUST NOT auto-resume
        _append_at_exact_id(
            816472,
            "Background notification check",
            display_kind="internal_notification",
        )
        mgr_still_paused = GoalManager(session_id=sid)
        assert mgr_still_paused.state is not None
        assert mgr_still_paused.state.status == "paused"
        assert bm.view(sid, hermes_home=isolated_hermes_home).status == "awaiting_principal"

        # 6. Strictly newer human-principal message (> 816284) auto-resumes both mission and goal to active
        newer_id = _append_at_exact_id(
            816500,
            "Proceed with Option A — implement deadline propagation seam.",
        )
        assert newer_id == 816500
        mgr_resumed = GoalManager(session_id=sid)
        assert mgr_resumed.state is not None
        assert mgr_resumed.state.status == "active"
        assert mgr_resumed.state.paused_reason is None
        mv_resumed = bm.view(sid, hermes_home=isolated_hermes_home)
        assert mv_resumed is not None
        assert mv_resumed.status == "active"
        assert mv_resumed.origin_message_db_id == 814947


class TestPrincipalAbandonmentAndCompactionMigrate:
    def test_explicit_goal_clear_abandons_mission_and_prevents_readoption(
        self,
        isolated_hermes_home: Path,
    ) -> None:
        sid = "local-clear-abandon"
        _ensure_session_and_append_user(sid, "Two-phase task to cancel")
        record_open_bridge_correlation(
            sid,
            "corr-clr-1",
            hermes_home=isolated_hermes_home,
            scope_tier="OPERATIONAL_TASK",
            mission_phase_index=1,
            mission_phases_total=2,
        )
        mgr = GoalManager(session_id=sid)
        assert mgr.is_active() is True

        # Explicit human /goal clear abandons mission with reason="principal_goal_clear"
        mgr.clear()
        mv = bm.view(sid, hermes_home=isolated_hermes_home)
        assert mv is not None
        assert mv.status == "abandoned"
        doc = json.loads(bm.bridge_mission_file(sid, hermes_home=isolated_hermes_home).read_text(encoding="utf-8"))
        assert doc["mission"]["status_reason"] == "principal_goal_clear"

        # Reloading GoalManager MUST NOT re-adopt the abandoned mission
        mgr_reload = GoalManager(session_id=sid)
        assert mgr_reload.has_goal() is False

    def test_judge_ttl_expiry_pause_and_migrate_keep_mission_active_and_reconcile_is_exception_safe(
        self,
        isolated_hermes_home: Path,
    ) -> None:
        sid_parent = "local-mig-parent"
        sid_child = "local-mig-child"
        _ensure_session_and_append_user(sid_parent, "Two-phase persistent mission")
        now = time.time()
        record_open_bridge_correlation(
            sid_parent,
            "corr-mig-1",
            hermes_home=isolated_hermes_home,
            scope_tier="BUGFIX_TRACK_B",
            mission_phase_index=1,
            mission_phases_total=2,
            ttl_seconds=30,
            now=now - 120.0,  # already expired TTL
        )
        mgr = GoalManager(session_id=sid_parent)
        assert mgr.state is not None
        mv_before = bm.view(sid_parent, hermes_home=isolated_hermes_home)
        assert mv_before is not None and mv_before.status == "active"

        # 1. TTL expiry and /goal unwait dismissal leave mission active
        mgr.state.waiting_on_bridge_correlation = "corr-mig-1"
        mgr.state.waiting_until = now - 60.0
        assert mgr.is_waiting() is False
        mgr.stop_waiting()
        mgr.pause("user-paused")
        mgr.resume()
        assert bm.view(sid_parent, hermes_home=isolated_hermes_home).status == "active"

        # 2. Compaction migrate_goal_to_session carries both goal and mission without abandoning
        assert migrate_goal_to_session(sid_parent, sid_child, reason="compression") is True
        mv_child = bm.view(sid_child, hermes_home=isolated_hermes_home)
        assert mv_child is not None
        assert mv_child.mission_id == mv_before.mission_id
        assert mv_child.status == "active"

        # Repeated loads adopt at most once
        mgr_child_1 = GoalManager(session_id=sid_child)
        created_1 = mgr_child_1.state.created_at
        mgr_child_2 = GoalManager(session_id=sid_child)
        assert mgr_child_2.state.created_at == created_1

        # 3. _reconcile_on_load is exception-safe when principal_lookup or reconcile raises
        mgr_safe = GoalManager(
            session_id="local-broken-lookup",
            principal_lookup=lambda _s: (_ for _ in ()).throw(RuntimeError("sqlite failure")),
        )
        assert mgr_safe.state is None
