"""TDD tests for `hermes_cli.bridge_mission` deep module (Tasks 1.1–1.4)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest


FIXTURES_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "bridge_mission" / "classifier_cases.json"


class TestPrincipalClassifier:
    def test_classifier_module_imports_under_bare_stdlib_without_hermes_packages(self) -> None:
        """Task 1.1: `bridge_mission.py` must import cleanly with zero Hermes package imports."""
        module_file = Path(__file__).resolve().parents[2] / "hermes_cli" / "bridge_mission.py"
        code = (
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('bm_isolated', r'{module_file}')\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "sys.modules['bm_isolated'] = mod\n"
            "spec.loader.exec_module(mod)\n"
            "hermes_loaded = [k for k in sys.modules if k.startswith(('hermes_', 'gateway', 'agent', 'persistence', 'tools'))]\n"
            "assert not hermes_loaded, f'unexpected hermes imports: {hermes_loaded}'\n"
            "assert isinstance(mod.MACHINE_ORIGIN_MARKERS_VERSION, int) and mod.MACHINE_ORIGIN_MARKERS_VERSION >= 1\n"
            "assert isinstance(mod.MACHINE_ORIGIN_MARKERS, tuple) and len(mod.MACHINE_ORIGIN_MARKERS) >= 4\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-E", "-S", "-c", "import site; " + code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"

    def test_classifier_matches_all_shared_fixture_cases(self) -> None:
        from hermes_cli import bridge_mission as bm

        payload = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
        assert payload["markers_version"] == bm.MACHINE_ORIGIN_MARKERS_VERSION
        for case in payload["cases"]:
            actual = bm.classify_principal_message(
                case["role"],
                case["content"],
                display_kind=case["display_kind"],
                display_metadata=case["display_metadata"],
            )
            assert actual == case["expected"], f"case {case['name']} expected {case['expected']}, got {actual}"

    def test_classifier_display_kind_and_metadata_take_precedence_over_human_looking_text(self) -> None:
        from hermes_cli import bridge_mission as bm

        assert bm.classify_principal_message("user", "confirmed") == "human_principal"
        assert (
            bm.classify_principal_message("user", "confirmed", display_kind="internal_notification")
            == "machine_origin"
        )
        assert (
            bm.classify_principal_message(
                "user",
                "confirmed",
                display_metadata=json.dumps({"turn_author": {"id": "hermes:agent4070", "is_bot": True}}),
            )
            == "machine_origin"
        )


def _write_corr_doc(
    hermes_home: Path,
    session_id: str,
    correlations: dict[str, dict],
    *,
    now: float = 1_733_920_000.0,
) -> Path:
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]
    path = hermes_home / "bridge_correlations" / f"{digest}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "session_id": session_id,
                "updated_at": now,
                "correlations": correlations,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return path


class TestMissionStoreAnchorAndReconcile:
    def test_first_mission_bound_request_anchors_db_id_756332_verbatim_principal(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-6c87b65b-incident-a"
        verbatim = (
            "PRs and issues to antigravity to independent review, then you share your analysis "
            "with antigravity to evaluate and provide the verdict to me. API_SERVER_KEY=super-secret-xyz"
        )
        _write_corr_doc(
            tmp_path,
            sid,
            {
                "corr-b8e2ba599634": {
                    "correlation_id": "corr-b8e2ba599634",
                    "session_id": sid,
                    "target_node": "agent4070",
                    "summary": "Phase 1 blind PR review",
                    "safety_mode": "read_only_default",
                    "workflow_round": 1,
                    "max_rounds": 3,
                    "commander_objective": "Model paraphrase of Phase 1 only",
                    "scope_tier": "OPERATIONAL_TASK",
                    "mission_phase_index": 1,
                    "mission_phases_total": 2,
                    "mission_phase_label": "Blind PR review",
                    "opened_at": 1_733_920_010.0,
                    "ttl_seconds": 900,
                    "expires_at": 1_733_920_910.0,
                    "status": "open",
                }
            },
        )

        mv = bm.reconcile(
            sid,
            principal_lookup=lambda _s: bm.PrincipalMessage(db_id=756332, content=verbatim),
            hermes_home=tmp_path,
            now=1_733_920_020.0,
        )
        assert mv is not None
        assert mv.status == "active"
        assert mv.origin_message_db_id == 756332
        assert mv.phases_total == 2
        assert mv.rounds_used == 1
        assert mv.max_mission_rounds == 6
        assert mv.pending == ((1, "Blind PR review"), (2, "Phase 2"))
        assert "super-secret-xyz" not in mv.objective_projection
        assert "<REDACTED_TOKEN>" in mv.objective_projection

        store_path = bm.bridge_mission_file(sid, hermes_home=tmp_path)
        assert store_path.is_file()
        doc = json.loads(store_path.read_text(encoding="utf-8"))
        assert doc["schema_version"] == 1
        assert doc["revision"] == 1
        mission = doc["mission"]
        assert mission["principal_source"] == "human_principal"
        assert mission["origin_message_db_id"] == 756332
        assert mission["principal_prompt_sha256"] == hashlib.sha256(verbatim.encode("utf-8")).hexdigest()
        assert "super-secret-xyz" not in mission["original_human_objective"]
        assert mission["approved_scope_tier"] == "OPERATIONAL_TASK"
        assert mission["phase1_objective_paraphrase"] == "Model paraphrase of Phase 1 only"
        assert len(mission["phases"]) == 2
        assert "corr-b8e2ba599634" in mission["bound_correlations"]
        assert mission["bound_correlations"]["corr-b8e2ba599634"]["phase_index"] == 1

    def test_anchor_objective_projection_truncates_at_2000_chars_with_full_sha256_suffix(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-long-objective"
        verbatim = "A" * 2105 + " tail-marker"
        expected_sha = hashlib.sha256(verbatim.encode("utf-8")).hexdigest()
        _write_corr_doc(
            tmp_path,
            sid,
            {
                "corr-long-1": {
                    "correlation_id": "corr-long-1",
                    "session_id": sid,
                    "workflow_round": 1,
                    "max_rounds": 3,
                    "scope_tier": "BUGFIX_TRACK_B",
                    "mission_phase_index": 1,
                    "mission_phases_total": 5,
                    "opened_at": 100.0,
                    "expires_at": 1000.0,
                    "status": "open",
                }
            },
        )
        mv = bm.reconcile(
            sid,
            principal_lookup=lambda _s: {"db_id": 99, "content": verbatim},
            hermes_home=tmp_path,
            now=110.0,
        )
        assert mv is not None
        assert mv.max_mission_rounds == 12  # min(3 * 5, 12)
        assert mv.objective_projection == ("A" * 2000) + f"…[sha256:{expected_sha[:12]}]"
        doc = json.loads(bm.bridge_mission_file(sid, hermes_home=tmp_path).read_text(encoding="utf-8"))
        assert doc["mission"]["principal_prompt_sha256"] == expected_sha

    def test_anchor_rewrite_rejected_and_leaves_store_byte_identical(self, tmp_path: Path) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-immutable-anchor"
        mv = bm.anchor_mission(
            sid,
            origin_message_db_id=500,
            verbatim_content="Original human objective",
            phases_total=2,
            approved_scope_tier="BUGFIX_TRACK_B",
            hermes_home=tmp_path,
            now=200.0,
        )
        assert mv.origin_message_db_id == 500
        store_path = bm.bridge_mission_file(sid, hermes_home=tmp_path)
        before_bytes = store_path.read_bytes()

        with pytest.raises(bm.MissionError) as exc_info:
            bm.anchor_mission(
                sid,
                origin_message_db_id=501,
                verbatim_content="Mutated human objective",
                phases_total=3,
                approved_scope_tier="OPERATIONAL_TASK",
                hermes_home=tmp_path,
                now=250.0,
            )
        assert exc_info.value.code == "mission_anchor_immutable"
        assert store_path.read_bytes() == before_bytes

    def test_reconcile_without_human_principal_marks_correlation_unanchored_without_creating_store(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-no-principal"
        corr_path = _write_corr_doc(
            tmp_path,
            sid,
            {
                "corr-unanchored-1": {
                    "correlation_id": "corr-unanchored-1",
                    "session_id": sid,
                    "workflow_round": 1,
                    "max_rounds": 3,
                    "scope_tier": "OPERATIONAL_TASK",
                    "mission_phase_index": 1,
                    "mission_phases_total": 2,
                    "opened_at": 300.0,
                    "expires_at": 1200.0,
                    "status": "open",
                }
            },
        )
        mv = bm.reconcile(
            sid,
            principal_lookup=lambda _s: None,
            hermes_home=tmp_path,
            now=310.0,
        )
        assert mv is None
        assert not bm.bridge_mission_file(sid, hermes_home=tmp_path).exists()
        corr_doc = json.loads(corr_path.read_text(encoding="utf-8"))
        rec = corr_doc["correlations"]["corr-unanchored-1"]
        assert rec["mission_state"] == "unanchored"
        assert rec["anchor_error"] == "mission_principal_unresolved"

    def test_concurrent_cas_writers_retry_and_preserve_both_transitions(self, tmp_path: Path) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-cas-race"
        bm.anchor_mission(
            sid,
            origin_message_db_id=1001,
            verbatim_content="Two-phase concurrent update test",
            phases_total=2,
            approved_scope_tier="BUGFIX_TRACK_B",
            hermes_home=tmp_path,
            now=100.0,
        )
        store_path = bm.bridge_mission_file(sid, hermes_home=tmp_path)
        start_barrier = threading.Barrier(2)
        retries_observed: list[int] = []
        errors: list[BaseException] = []

        def _writer(tag: str) -> None:
            local_attempts = 0
            try:
                def _transform(doc: dict) -> tuple[dict, str]:
                    nonlocal local_attempts
                    local_attempts += 1
                    if local_attempts == 1:
                        start_barrier.wait(timeout=5.0)
                    mission = doc["mission"]
                    bc = dict(mission.get("bound_correlations") or {})
                    bc[f"corr-{tag}"] = {"phase_index": 1, "round": len(bc) + 1}
                    mission["bound_correlations"] = bc
                    mission["rounds_used"] = len(bc)
                    return doc, tag

                bm._cas_update_doc(store_path, sid, _transform, now=120.0)
                retries_observed.append(local_attempts)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=_writer, args=("w1",))
        t2 = threading.Thread(target=_writer, args=("w2",))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert not errors
        assert sorted(retries_observed) == [1, 2]
        final_doc = json.loads(store_path.read_text(encoding="utf-8"))
        assert final_doc["revision"] == 3  # 1 (anchor) + 2 concurrent commits
        assert set(final_doc["mission"]["bound_correlations"].keys()) == {"corr-w1", "corr-w2"}
        assert final_doc["mission"]["rounds_used"] == 2


class TestPhaseLedgerReplyLifecycleAndBudget:
    def test_four_distinct_correlation_ids_accumulate_rounds_used_to_four(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-budget-4corrs"
        corrs = {
            f"corr-r{i}": {
                "correlation_id": f"corr-r{i}",
                "session_id": sid,
                "workflow_round": 1,
                "max_rounds": 3,
                "scope_tier": "BUGFIX_TRACK_B",
                "mission_phase_index": 1,
                "mission_phases_total": 2,
                "opened_at": 100.0 + i,
                "expires_at": 1000.0 + i,
                "status": "open",
            }
            for i in range(1, 5)
        }
        _write_corr_doc(tmp_path, sid, corrs)
        mv = bm.reconcile(
            sid,
            principal_lookup=lambda _s: bm.PrincipalMessage(db_id=10, content="Fix bug across 2 phases"),
            hermes_home=tmp_path,
            now=200.0,
        )
        assert mv is not None
        assert mv.rounds_used == 4
        assert mv.max_mission_rounds == 6

    def test_unconfirmed_prepare_never_closes_phase_until_confirm_reply(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-two-step-prepare"
        _write_corr_doc(
            tmp_path,
            sid,
            {
                "corr-p1": {
                    "correlation_id": "corr-p1",
                    "session_id": sid,
                    "workflow_round": 1,
                    "max_rounds": 3,
                    "scope_tier": "OPERATIONAL_TASK",
                    "mission_phase_index": 1,
                    "mission_phases_total": 2,
                    "mission_phase_label": "Blind PR review",
                    "opened_at": 100.0,
                    "expires_at": 1000.0,
                    "status": "open",
                }
            },
        )
        bm.reconcile(
            sid,
            principal_lookup=lambda _s: bm.PrincipalMessage(db_id=42, content="Two phase review"),
            hermes_home=tmp_path,
            now=110.0,
        )

        rec = bm.record_reply(
            sid,
            "corr-p1",
            body="## 1. Task Outcome\nCOMPLETE (Phase 1 of 2)\n\n## 3. Formal Eligibility / Verdict\nAPPROVED",
            idempotency_key="idem-p1-a",
            hermes_home=tmp_path,
            now=120.0,
        )
        assert rec is not None
        assert rec.admission_state == "pending"
        assert rec.phase_closed is True
        assert rec.snapshot.pending == ((2, "Phase 2"),)

        # Before confirm_reply, on-disk phase ledger MUST still have phase 1 pending!
        before_confirm = bm.view(sid, hermes_home=tmp_path)
        assert before_confirm is not None
        assert before_confirm.next_pending() == (1, "Blind PR review")
        assert before_confirm.is_complete() is False

        confirmed = bm.confirm_reply(
            sid,
            "corr-p1",
            idempotency_key="idem-p1-a",
            hermes_home=tmp_path,
            now=121.0,
        )
        assert confirmed is not None
        assert confirmed.next_pending() == (2, "Phase 2")
        assert confirmed.is_complete() is False

        # Binding a new REQUEST to closed phase 1 raises mission_phase_closed
        with pytest.raises(bm.MissionError) as exc_info:
            bm.bind_request(
                sid,
                "corr-illegal-p1-reopen",
                phase_index=1,
                hermes_home=tmp_path,
                now=125.0,
            )
        assert exc_info.value.code == "mission_phase_closed"

    def test_replay_records_once_and_returns_identical_frozen_snapshot_after_revision_bump(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-replay-frozen-snapshot"
        _write_corr_doc(
            tmp_path,
            sid,
            {
                "corr-p1": {
                    "correlation_id": "corr-p1",
                    "session_id": sid,
                    "workflow_round": 1,
                    "max_rounds": 3,
                    "scope_tier": "OPERATIONAL_TASK",
                    "mission_phase_index": 1,
                    "mission_phases_total": 2,
                    "mission_phase_label": "Phase 1 review",
                    "opened_at": 100.0,
                    "expires_at": 1000.0,
                    "status": "open",
                }
            },
        )
        bm.reconcile(
            sid,
            principal_lookup=lambda _s: bm.PrincipalMessage(db_id=77, content="2-phase workflow"),
            hermes_home=tmp_path,
            now=110.0,
        )
        reply_body = "Task Outcome: COMPLETE (Phase 1 of 2)\nVerdict: APPROVED"
        rec1 = bm.record_reply(
            sid, "corr-p1", body=reply_body, idempotency_key="idem-1", hermes_home=tmp_path, now=120.0
        )
        assert rec1 is not None
        mv_after_p1 = bm.confirm_reply(
            sid, "corr-p1", idempotency_key="idem-1", hermes_home=tmp_path, now=121.0
        )
        assert mv_after_p1 is not None
        rev_after_p1 = mv_after_p1.revision

        # Now Phase 2 REQUEST is dispatched, bumping rounds_used to 2 and revision
        mv_after_p2_req = bm.bind_request(
            sid,
            "corr-p2",
            phase_index=2,
            phase_label="Phase 2 verdict",
            hermes_home=tmp_path,
            now=130.0,
        )
        assert mv_after_p2_req.rounds_used == 2
        assert mv_after_p2_req.revision > rev_after_p1

        # Sender retries original Phase 1 REPLY with same (corr-p1, idem-1)
        rec_retry = bm.record_reply(
            sid, "corr-p1", body=reply_body, idempotency_key="idem-1", hermes_home=tmp_path, now=140.0
        )
        assert rec_retry is not None
        assert rec_retry.snapshot == rec1.snapshot
        assert rec_retry.snapshot.status_line == rec1.snapshot.status_line
        assert rec_retry.snapshot.rounds_used == 1  # frozen at first admission, NOT 2!

        mv_after_retry = bm.confirm_reply(
            sid, "corr-p1", idempotency_key="idem-1", hermes_home=tmp_path, now=141.0
        )
        assert mv_after_retry is not None
        assert mv_after_retry.rounds_used == 2  # unchanged by replay
        doc = json.loads(bm.bridge_mission_file(sid, hermes_home=tmp_path).read_text(encoding="utf-8"))
        assert len(doc["mission"]["reply_records"]) == 1

    def test_partial_blocked_and_unparsed_outcomes_keep_phase_pending(self, tmp_path: Path) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-non-complete"
        bm.anchor_mission(
            sid,
            origin_message_db_id=88,
            verbatim_content="Single phase check",
            phases_total=1,
            approved_scope_tier="BUGFIX_TRACK_B",
            hermes_home=tmp_path,
            now=100.0,
        )
        for idx, (body, expected_outcome) in enumerate(
            [
                ("Task Outcome: PARTIAL\nStill running slice 2.", "PARTIAL"),
                ("Task Outcome: BLOCKED\nNeed fixture details.", "BLOCKED"),
                ("Informal prose without any structured outcome header.", "UNPARSED"),
            ],
            start=1,
        ):
            cid = f"corr-attempt-{idx}"
            bm.bind_request(sid, cid, phase_index=1, hermes_home=tmp_path, now=100.0 + idx * 10)
            rec = bm.record_reply(
                sid, cid, body=body, idempotency_key=f"idem-{idx}", hermes_home=tmp_path, now=105.0 + idx * 10
            )
            assert rec is not None
            assert rec.outcome == expected_outcome
            assert rec.phase_closed is False
            mv = bm.confirm_reply(sid, cid, idempotency_key=f"idem-{idx}", hermes_home=tmp_path, now=106.0 + idx * 10)
            assert mv is not None
            assert mv.next_pending() == (1, "Phase 1")
            assert mv.is_complete() is False

        # After 3 rounds of max_mission_rounds=3 with phase 1 still pending -> budget_exhausted
        final_mv = bm.view(sid, hermes_home=tmp_path)
        assert final_mv is not None
        assert final_mv.status == "budget_exhausted"
        assert final_mv.budget_exhausted() is True

    def test_changes_requested_and_h13_tier_aware_content_rejected_vs_advisory_operational_task(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        # 1. BUGFIX_TRACK_B: COMPLETE + CHANGES_REQUESTED and COMPLETE + content REJECTED keep phase pending
        sid_track_b = "local-track-b-reentry"
        bm.anchor_mission(
            sid_track_b,
            origin_message_db_id=201,
            verbatim_content="Fix regression with peer review",
            phases_total=1,
            approved_scope_tier="BUGFIX_TRACK_B",
            hermes_home=tmp_path,
            now=100.0,
        )
        bm.bind_request(sid_track_b, "corr-b1", phase_index=1, hermes_home=tmp_path, now=101.0)
        r1 = bm.record_reply(
            sid_track_b,
            "corr-b1",
            body="Task Outcome: COMPLETE\nVerdict: CHANGES_REQUESTED",
            idempotency_key="idem-b1",
            hermes_home=tmp_path,
            now=102.0,
        )
        assert r1 is not None and r1.phase_closed is False
        mv1 = bm.confirm_reply(sid_track_b, "corr-b1", idempotency_key="idem-b1", hermes_home=tmp_path, now=103.0)
        assert mv1 is not None and mv1.status == "active" and mv1.next_pending() == (1, "Phase 1")

        # Round 2 binds to same phase 1 and tests content REJECTED (without SCOPE_DRIFT) on BUGFIX_TRACK_B
        mv_r2 = bm.bind_request(
            sid_track_b, "corr-b2", phase_index=1, workflow_round=2, hermes_home=tmp_path, now=110.0
        )
        assert mv_r2.rounds_used == 2
        r2 = bm.record_reply(
            sid_track_b,
            "corr-b2",
            body="Task Outcome: COMPLETE\nFormal eligibility/verdict: REJECTED\nMissing edge-case test.",
            idempotency_key="idem-b2",
            hermes_home=tmp_path,
            now=112.0,
        )
        assert r2 is not None and r2.phase_closed is False
        mv2 = bm.confirm_reply(sid_track_b, "corr-b2", idempotency_key="idem-b2", hermes_home=tmp_path, now=113.0)
        assert mv2 is not None and mv2.status == "active" and mv2.next_pending() == (1, "Phase 1")

        # Round 3 APPROVED closes phase 1 and completes the mission
        bm.bind_request(sid_track_b, "corr-b3", phase_index=1, workflow_round=3, hermes_home=tmp_path, now=120.0)
        bm.record_reply(
            sid_track_b,
            "corr-b3",
            body="Task Outcome: COMPLETE\nVerdict: APPROVED",
            idempotency_key="idem-b3",
            hermes_home=tmp_path,
            now=121.0,
        )
        mv3 = bm.confirm_reply(sid_track_b, "corr-b3", idempotency_key="idem-b3", hermes_home=tmp_path, now=122.0)
        assert mv3 is not None and mv3.is_complete() is True and mv3.status == "complete"

        # 2. H13: OPERATIONAL_TASK (advisory): COMPLETE + content REJECTED (without SCOPE_DRIFT) CLOSES Phase 1!
        sid_op = "local-operational-h13"
        bm.anchor_mission(
            sid_op,
            origin_message_db_id=301,
            verbatim_content="2-phase PR review where PR has defects",
            phases_total=2,
            approved_scope_tier="OPERATIONAL_TASK",
            hermes_home=tmp_path,
            now=200.0,
        )
        bm.bind_request(sid_op, "corr-op1", phase_index=1, hermes_home=tmp_path, now=201.0)
        r_op = bm.record_reply(
            sid_op,
            "corr-op1",
            body="Task Outcome: COMPLETE (Phase 1 of 2)\nFormal eligibility/verdict: REJECTED\nPR #12 has a bug.",
            idempotency_key="idem-op1",
            hermes_home=tmp_path,
            now=202.0,
        )
        assert r_op is not None
        assert r_op.phase_closed is True
        mv_op = bm.confirm_reply(sid_op, "corr-op1", idempotency_key="idem-op1", hermes_home=tmp_path, now=203.0)
        assert mv_op is not None
        assert mv_op.status == "active"
        assert mv_op.next_pending() == (2, "Phase 2")

    def test_rejected_scope_drift_moves_mission_to_awaiting_principal_until_newer_human_message(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-scope-drift"
        bm.anchor_mission(
            sid,
            origin_message_db_id=400,
            verbatim_content="Operational PR review",
            phases_total=2,
            approved_scope_tier="OPERATIONAL_TASK",
            hermes_home=tmp_path,
            now=100.0,
        )
        bm.bind_request(sid, "corr-sd1", phase_index=1, hermes_home=tmp_path, now=101.0)
        rec = bm.record_reply(
            sid,
            "corr-sd1",
            body="Task Outcome: COMPLETE\nVerdict: REJECTED: SCOPE_DRIFT",
            idempotency_key="idem-sd1",
            hermes_home=tmp_path,
            now=102.0,
        )
        assert rec is not None
        assert rec.phase_closed is False
        assert rec.snapshot.status == "awaiting_principal"
        assert rec.snapshot.should_escalate() is True

        mv = bm.confirm_reply(sid, "corr-sd1", idempotency_key="idem-sd1", hermes_home=tmp_path, now=103.0)
        assert mv is not None
        assert mv.status == "awaiting_principal"
        assert mv.next_pending() == (1, "Phase 1")

        # Further REQUEST fails while awaiting_principal
        with pytest.raises(bm.MissionError) as exc_info:
            bm.bind_request(sid, "corr-sd2", phase_index=1, hermes_home=tmp_path, now=104.0)
        assert exc_info.value.code == "mission_closed_awaiting_principal"

        # Same principal db_id=400 does NOT resume
        mv_still = bm.reconcile(
            sid,
            principal_lookup=lambda _s: bm.PrincipalMessage(db_id=400, content="Operational PR review"),
            hermes_home=tmp_path,
            now=105.0,
        )
        assert mv_still is not None and mv_still.status == "awaiting_principal"

        # Newer human_principal db_id=405 resumes mission to active
        mv_resumed = bm.reconcile(
            sid,
            principal_lookup=lambda _s: bm.PrincipalMessage(db_id=405, content="Re-scoped approved, proceed"),
            hermes_home=tmp_path,
            now=106.0,
        )
        assert mv_resumed is not None and mv_resumed.status == "active"

    def test_closed_mission_restart_rule_and_abandon_migrate_and_deterministic_render(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm
        from hermes_cli.bridge_correlations import (
            clear_session_bridge_correlations,
            record_open_bridge_correlation,
        )

        sid = "local-lifecycle"
        record_open_bridge_correlation(
            sid,
            "corr-exp",
            hermes_home=tmp_path,
            ttl_seconds=10,
            now=100.0,
        )
        bm.anchor_mission(
            sid,
            origin_message_db_id=500,
            verbatim_content="Lifecycle test objective",
            phases_total=2,
            approved_scope_tier="OPERATIONAL_TASK",
            hermes_home=tmp_path,
            now=100.0,
        )
        bm.bind_request(sid, "corr-exp", phase_index=1, hermes_home=tmp_path, now=101.0)

        # Dismissal never closes a phase
        clear_session_bridge_correlations(sid, hermes_home=tmp_path, reason="paused", now=105.0)
        mv_open = bm.view(sid, hermes_home=tmp_path)
        assert mv_open is not None
        assert mv_open.next_pending() == (1, "Phase 1")
        assert mv_open.is_complete() is False

        # Two renders of the same view/snapshot are byte-identical
        line1 = bm.render_status_line(
            mv_open, closed_correlation_id="corr-exp", closed_phase=1, outcome="COMPLETE"
        )
        line2 = bm.render_status_line(
            mv_open, closed_correlation_id="corr-exp", closed_phase=1, outcome="COMPLETE"
        )
        assert line1 == line2
        assert line1.startswith("Mission-Status:")
        assert mv_open.mission_id in line1
        assert "1/6" in line1

        # Compaction migrate carries mission unchanged without abandoning
        child_sid = "local-lifecycle-child"
        assert bm.migrate(sid, child_sid, hermes_home=tmp_path) is True
        mv_child = bm.view(child_sid, hermes_home=tmp_path)
        assert mv_child is not None
        assert mv_child.mission_id == mv_open.mission_id
        assert mv_child.status == "active"

        # Explicit abandon marks status="abandoned" with reason="principal_goal_clear"
        mv_abandoned = bm.abandon(child_sid, reason="principal_goal_clear", hermes_home=tmp_path)
        assert mv_abandoned is not None
        assert mv_abandoned.status == "abandoned"

        # Cannot restart from same origin_message_db_id=500, CAN start new mission from db_id=510
        with pytest.raises(bm.MissionError) as exc_info:
            bm.anchor_mission(
                child_sid,
                origin_message_db_id=500,
                verbatim_content="Same message",
                phases_total=1,
                hermes_home=tmp_path,
                now=200.0,
            )
        assert exc_info.value.code == "mission_closed_awaiting_principal"

        mv_new = bm.anchor_mission(
            child_sid,
            origin_message_db_id=510,
            verbatim_content="Brand new human message",
            phases_total=1,
            hermes_home=tmp_path,
            now=210.0,
        )
        assert mv_new.mission_id != mv_open.mission_id
        assert mv_new.origin_message_db_id == 510
        assert mv_new.status == "active"


class TestBridgeCorrelationsMissionPassthrough:
    def test_omitted_mission_fields_keep_record_byte_compatible_and_present_fields_migrate(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli.bridge_correlations import (
            bridge_correlation_file,
            get_bridge_correlation_for_sessions,
            migrate_session_bridge_correlations,
            record_open_bridge_correlation,
        )

        # 1. Omitted mission fields -> exact legacy keys only (byte-compatible)
        legacy = record_open_bridge_correlation(
            "sid-legacy",
            "corr-legacy-1",
            hermes_home=tmp_path,
            target_node="agent4070",
            target_session="agy-1",
            summary="Legacy check",
            now=500.0,
        )
        expected_legacy_keys = {
            "correlation_id",
            "session_id",
            "target_node",
            "target_session",
            "summary",
            "safety_mode",
            "workflow_round",
            "max_rounds",
            "commander_objective",
            "scope_tier",
            "opened_at",
            "ttl_seconds",
            "expires_at",
            "status",
        }
        assert set(legacy.keys()) == expected_legacy_keys
        raw_legacy_json = json.loads(
            bridge_correlation_file("sid-legacy", hermes_home=tmp_path).read_text(encoding="utf-8")
        )
        assert set(raw_legacy_json["correlations"]["corr-legacy-1"].keys()) == expected_legacy_keys

        # 2. Provided mission fields -> persisted and carried by migrate_session_bridge_correlations
        rec = record_open_bridge_correlation(
            "sid-parent",
            "corr-msn-1",
            hermes_home=tmp_path,
            summary="Phase 1 blind review",
            commander_objective="Review PRs",
            scope_tier="OPERATIONAL_TASK",
            mission_phase_index=1,
            mission_phases_total=2,
            mission_phase_label="Blind PR review",
            mission_phase_objective="Inspect PR diff without Hermes framing",
            max_mission_rounds=6,
            now=600.0,
        )
        assert rec["mission_phase_index"] == 1
        assert rec["mission_phases_total"] == 2
        assert rec["mission_phase_label"] == "Blind PR review"
        assert rec["mission_phase_objective"] == "Inspect PR diff without Hermes framing"
        assert rec["max_mission_rounds"] == 6

        migrated = migrate_session_bridge_correlations(
            "sid-parent",
            "sid-child",
            hermes_home=tmp_path,
            now=610.0,
        )
        assert migrated == 1
        carried = get_bridge_correlation_for_sessions(["sid-child"], "corr-msn-1", hermes_home=tmp_path)
        assert carried is not None
        assert carried["session_id"] == "sid-child"
        assert carried["mission_phase_index"] == 1
        assert carried["mission_phases_total"] == 2
        assert carried["mission_phase_label"] == "Blind PR review"
        assert carried["mission_phase_objective"] == "Inspect PR diff without Hermes framing"
        assert carried["max_mission_rounds"] == 6

    def test_utf8_bom_mission_file_reads_cleanly_and_labeled_verdict_beats_findings_bullet(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        sid = "local-utf8-bom-check"
        mv = bm.anchor_mission(
            sid,
            origin_message_db_id=601,
            verbatim_content="Verify BOM-tolerant JSON read",
            phases_total=1,
            hermes_home=tmp_path,
            now=100.0,
        )
        store_path = bm.bridge_mission_file(sid, hermes_home=tmp_path)
        # Re-save with UTF-8 BOM (as Windows Set-Content / Out-File would produce)
        raw_text = store_path.read_text(encoding="utf-8-sig")
        store_path.write_bytes(b"\xef\xbb\xbf" + raw_text.encode("utf-8"))

        reloaded = bm.view(sid, hermes_home=tmp_path)
        assert reloaded is not None
        assert reloaded.mission_id == mv.mission_id

        # Labeled Formal eligibility/verdict: APPROVED wins over a Part-2 bullet mentioning REJECTED: SCOPE_DRIFT
        body = (
            "## 1. Task Outcome\nCOMPLETE\n\n"
            "## 2. Findings\n- REJECTED: SCOPE_DRIFT was properly tested in unit suite.\n\n"
            "## 3. Formal Eligibility / Verdict\nAPPROVED"
        )
        assert bm.parse_formal_verdict(body) == "APPROVED"

    def test_parenthesized_bracketed_and_part_numbered_headings_parse_deterministically_and_fail_closed_on_fences_and_prose(
        self,
    ) -> None:
        from hermes_cli import bridge_mission as bm

        # 1. Exact msg#782383 shape: parenthesized headings + newline value + Verdict: APPROVED
        msg_782383_body = (
            "## (1) Task outcome\n"
            "COMPLETE\n\n"
            "## (2) Findings and evidence\n"
            "- Verified 3-way byte parity and 158 passed tests.\n\n"
            "## (3) Formal eligibility/verdict\n"
            "Verdict: APPROVED\n"
        )
        assert bm.parse_task_outcome(msg_782383_body) == "COMPLETE"
        assert bm.parse_formal_verdict(msg_782383_body) == "APPROVED"
        assert bm._evaluate_phase_closure("verify", "COMPLETE", "APPROVED") == (True, False)
        assert bm._evaluate_phase_closure(
            outcome="COMPLETE", verdict="APPROVED", approved_scope_tier="BUGFIX_TRACK_B"
        ) == (True, False)

        # 2. Direct newline verdict without repeating "Verdict:" under parenthesized heading
        direct_verdict_body = (
            "## (1) Task outcome\n"
            "COMPLETE\n\n"
            "## (3) Formal eligibility/verdict\n"
            "APPROVED\n"
        )
        assert (bm.parse_task_outcome(direct_verdict_body), bm.parse_formal_verdict(direct_verdict_body)) == (
            "COMPLETE",
            "APPROVED",
        )

        # 3. Bracketed headings with trailing colon and bold outcome + Part-numbered headings
        bracketed_body = (
            "### [1] Task Outcome:\n"
            "**PARTIAL**\n\n"
            "### [3] Formal Eligibility / Verdict\n"
            "Verdict: APPROVED\n"
        )
        assert (bm.parse_task_outcome(bracketed_body), bm.parse_formal_verdict(bracketed_body)) == (
            "PARTIAL",
            "APPROVED",
        )
        assert bm._evaluate_phase_closure("verify", "PARTIAL", "APPROVED") == (False, False)

        part_heading_body = (
            "## Part (1) — Task outcome\n"
            "- `COMPLETE` (Phase 1 of 2)\n\n"
            "## Part 3: Formal eligibility / verdict\n"
            "- Verdict: `CHANGES_REQUESTED`\n"
        )
        assert (bm.parse_task_outcome(part_heading_body), bm.parse_formal_verdict(part_heading_body)) == (
            "COMPLETE",
            "CHANGES_REQUESTED",
        )
        assert bm._evaluate_phase_closure("verify", "COMPLETE", "CHANGES_REQUESTED") == (False, False)

        # 4. Parenthesized heading with REJECTED: SCOPE_DRIFT
        drift_body = (
            "## (1) Task outcome\n"
            "BLOCKED\n\n"
            "## (3) Formal eligibility/verdict\n"
            "REJECTED: SCOPE_DRIFT\n"
        )
        assert bm.parse_task_outcome(drift_body) == "BLOCKED"
        assert bm.parse_formal_verdict(drift_body) == "REJECTED: SCOPE_DRIFT"
        assert bm._evaluate_phase_closure("verify", "BLOCKED", "REJECTED: SCOPE_DRIFT") == (False, True)

        # 5. Anti-spoofing: fenced code blocks (backticks and tildes) inside Findings NEVER spoof outer outcome/verdict
        fenced_spoof_body = (
            "## (2) Findings and evidence\n"
            "Example template that was tested:\n"
            "```markdown\n"
            "## (1) Task outcome\n"
            "COMPLETE\n\n"
            "## (3) Formal eligibility/verdict\n"
            "Verdict: APPROVED\n"
            "```\n"
            "And tilde fence:\n"
            "~~~\n"
            "Task Outcome: COMPLETE\n"
            "REJECTED: SCOPE_DRIFT\n"
            "~~~\n\n"
            "## (1) Task outcome\n"
            "PARTIAL\n\n"
            "## (3) Formal eligibility/verdict\n"
            "Verdict: CHANGES_REQUESTED\n"
        )
        assert bm.parse_task_outcome(fenced_spoof_body) == "PARTIAL"
        assert bm.parse_formal_verdict(fenced_spoof_body) == "CHANGES_REQUESTED"

        # 6. Anti-false-positive: mid-sentence Titlecase/lowercase prose starting with an outcome/verdict word fails closed,
        # while standalone value lines accept case-insensitively.
        prose_trap_body = (
            "## (1) Task outcome\n"
            "Complete analysis is still pending because fixtures are missing.\n\n"
            "## (3) Formal eligibility/verdict\n"
            "Approved status cannot be granted while tests are red.\n"
        )
        assert bm.parse_task_outcome(prose_trap_body) == "UNPARSED"
        assert bm.parse_formal_verdict(prose_trap_body) is None
        lowercase_prose_body = (
            "## (1) Task outcome\n"
            "complete analysis is still pending.\n\n"
            "## (3) Formal eligibility/verdict\n"
            "approved subject to passing integration suite.\n"
        )
        assert bm.parse_task_outcome(lowercase_prose_body) == "UNPARSED"
        assert bm.parse_formal_verdict(lowercase_prose_body) is None

        standalone_case_insensitive_body = (
            "## (1) Task outcome\n"
            "Complete.\n\n"
            "## (3) Formal eligibility/verdict\n"
            "approved\n"
        )
        assert bm.parse_task_outcome(standalone_case_insensitive_body) == "COMPLETE"
        assert bm.parse_formal_verdict(standalone_case_insensitive_body) == "APPROVED"

    def test_verdict_and_outcome_parser_handles_trailing_prose_bold_colons_fences_blockquotes_and_linear_time(
        self, tmp_path: Path
    ) -> None:
        import time
        from hermes_cli import bridge_mission as bm

        # 1. Fail-closed E2E via record_reply on BUGFIX_TRACK_B: trailing prose and bold colons NEVER degrade verdict to None
        fail_closed_cases = [
            (
                "trailing-for-staged-tree",
                "## (1) Task outcome\nCOMPLETE\n\n## (3) Formal Eligibility / Verdict\nVerdict: CHANGES_REQUESTED for staged tree X",
                "CHANGES_REQUESTED",
                "active",
            ),
            (
                "msg-741229-parenthetical-and-trailing-clause",
                "## (1) Task outcome\nCOMPLETE\n\n## (3) Formal Eligibility / Verdict\n"
                "VERDICT: CHANGES_REQUESTED (1 empirically reproduced blocker) for the offline transport gate",
                "CHANGES_REQUESTED",
                "active",
            ),
            (
                "bold-colon-inside",
                "Task Outcome: COMPLETE\n**Verdict:** CHANGES_REQUESTED",
                "CHANGES_REQUESTED",
                "active",
            ),
            (
                "bold-colon-outside-and-comma-tail",
                "**Task outcome**: COMPLETE\n**Verdict**: CHANGES_REQUESTED, see findings",
                "CHANGES_REQUESTED",
                "active",
            ),
            (
                "bold-whole-line",
                "**Task outcome: COMPLETE**\n**Verdict: CHANGES_REQUESTED**",
                "CHANGES_REQUESTED",
                "active",
            ),
            (
                "closing-fence-with-trailing-spaces-before-verdict",
                "## (1) Task outcome\nCOMPLETE\n\n## (2) Findings\n```python\nx = 1\n```   \n\n## (3) Verdict\nVerdict: CHANGES_REQUESTED\n",
                "CHANGES_REQUESTED",
                "active",
            ),
            (
                "scope-drift-with-trailing-because",
                "Task Outcome: COMPLETE\nVerdict: REJECTED: SCOPE_DRIFT because the diff touches out-of-scope infra",
                "REJECTED: SCOPE_DRIFT",
                "awaiting_principal",
            ),
        ]
        for idx, (label, body, expected_verdict, expected_status) in enumerate(fail_closed_cases, start=1):
            sid = f"sid-verdict-reg-{idx}"
            bm.anchor_mission(
                sid,
                origin_message_db_id=idx,
                verbatim_content="Fix parser regression",
                phases_total=1,
                approved_scope_tier="BUGFIX_TRACK_B",
                hermes_home=tmp_path,
                now=100.0,
            )
            bm.bind_request(sid, f"corr-{idx}", phase_index=1, hermes_home=tmp_path, now=101.0)
            rec = bm.record_reply(
                sid,
                f"corr-{idx}",
                body=body,
                idempotency_key=f"idem-{idx}",
                hermes_home=tmp_path,
                now=102.0,
            )
            assert rec is not None, label
            assert rec.outcome == "COMPLETE", label
            assert rec.verdict == expected_verdict, f"{label}: got {rec.verdict!r}"
            assert rec.phase_closed is False, f"{label}: unexpectedly closed phase"
            assert rec.snapshot.status == expected_status, f"{label}: got {rec.snapshot.status!r}"

        # 2. Real corpus shapes (#701674/#701546, #749958/#749896, #666260, #741290, #756004, #745613)
        corpus_positive_cases = [
            (
                "**1. Task outcome:** `COMPLETE`\n\n**3. Formal eligibility/verdict:** `NOT_REQUESTED`\n",
                "COMPLETE",
                "NOT_REQUESTED",
            ),
            (
                "## (1) Task Outcome\n"
                "**COMPLETE** (read-only code review & independent verification on staged tree `9804455362eb`)\n\n"
                "## (3) Formal Eligibility / Verdict\n"
                "- **Verdict**: **`APPROVED`** for staged merge tree `9804455362eb` in `O:/workspaces/.worktrees/wt-hermes`\n",
                "COMPLETE",
                "APPROVED",
            ),
            (
                "# Independent Read-Only Review Verdict\n\n"
                "**Verdict:** **`APPROVED`** *(exploration document + scoped remediation approved separately)*\n",
                "UNPARSED",
                "APPROVED",
            ),
            (
                "VERDICT: APPROVED for the Option A Step 2 offline transport evidence gate only.\n",
                "UNPARSED",
                "APPROVED",
            ),
            (
                "Task Outcome: COMPLETE\nVerdict: APPROVED, see findings\n",
                "COMPLETE",
                "APPROVED",
            ),
            (
                "### 1. Task outcome\nCOMPLETE\n\n### 3. Formal eligibility/verdict\n"
                "**APPROVED** *(Plan Review Verdict: proposed closure sequence is APPROVED subject to corrections)*\n",
                "COMPLETE",
                "APPROVED",
            ),
            (
                "Task Outcome: COMPLETE\nVerdict: REJECTED (no SCOPE_DRIFT — unit test failed)\n",
                "COMPLETE",
                "REJECTED",
            ),
        ]
        for body, want_outcome, want_verdict in corpus_positive_cases:
            assert bm.parse_task_outcome(body) == want_outcome, body
            assert bm.parse_formal_verdict(body) == want_verdict, body

        # 3. Anti-spoofing: blockquotes, nested/unterminated fences, inline code literals, 4-space code blocks, compound tokens
        spoof_cases = [
            "> Task Outcome: COMPLETE\n> Verdict: APPROVED\n",
            "  > ## (1) Task outcome\n  > COMPLETE\n  > Verdict: APPROVED\n",
            "## (1) Task outcome\n> COMPLETE\n\n## (3) Verdict\n> APPROVED\n",
            "````\n```\nTask Outcome: COMPLETE\n```\nVerdict: APPROVED\n````\n",
            "Intro\n```\nTask Outcome: COMPLETE\nVerdict: APPROVED\n",
            "I believe the Task Outcome: COMPLETE and Verdict: APPROVED by me.\n",
            "The field `Task Outcome: COMPLETE` is required.\n",
            "  - `Verdict: APPROVED`\n  - `Task Outcome: COMPLETE`\n",
            "Example:\n\n    Task Outcome: COMPLETE\n    Verdict: APPROVED\n",
            "Task Outcome: COMPLETEX\nVerdict: APPROVED_WITH_CONDITIONS\n",
            "Task Outcome: INCOMPLETE\nVerdict: NOT APPROVED\n",
            "Task Outcome: NOT COMPLETE\nVerdict: APPROVED/REJECTED\n",
            "Verdict: Rejected: Scope_Drift because lowercase drift prose must fail\n",
        ]
        for body in spoof_cases:
            assert bm.parse_task_outcome(body) == "UNPARSED", body
            assert bm.parse_formal_verdict(body) is None, body

        # Inline triple-backtick span on a single line is preserved by _strip_fenced_code_blocks (CommonMark §4.5)
        assert "```inline```" in bm._strip_fenced_code_blocks("before\n```inline```\nafter\n")

        # 4. O(N) non-backtracking performance bound (< 10ms on 40k spaces AND 10k newlines)
        adversarial_inputs = [
            ("40k_spaces", "Task Outcome" + (" " * 40_000) + "x\n"),
            ("40k_dashes", "Task Outcome" + ("-" * 40_000) + "x\n"),
            ("10k_newlines", "Verdict" + (" \n" * 10_000) + "x"),
        ]
        # Warm-up call
        bm.parse_task_outcome("Task Outcome: COMPLETE")
        bm.parse_formal_verdict("Verdict: APPROVED")
        for name, payload in adversarial_inputs:
            t0 = time.perf_counter()
            o = bm.parse_task_outcome(payload)
            v = bm.parse_formal_verdict(payload)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert o == "UNPARSED" and v is None, name
            assert elapsed_ms < 10.0, f"{name} took {elapsed_ms:.2f}ms (limit 10ms)"


class TestMissionReplyExecutionPosture:
    def test_classify_mission_reply_posture_covers_all_phase_and_ceiling_transitions(
        self, tmp_path: Path
    ) -> None:
        from hermes_cli import bridge_mission as bm

        # 1. Multi-phase mission: Phase 1 CHANGES_REQUESTED under worktree_auto_iterate -> authorized_worktree_apply
        sid_apply = "msn-posture-apply"
        bm.anchor_mission(
            sid_apply,
            origin_message_db_id=10,
            verbatim_content="Fix bug in isolated worktree and verify in two phases",
            phases_total=2,
            approved_scope_tier="BUGFIX_TRACK_B",
            hermes_home=tmp_path,
            now=100.0,
        )
        bm.bind_request(sid_apply, "corr-p1-cr", phase_index=1, hermes_home=tmp_path, now=101.0)
        rec_cr = bm.record_reply(
            sid_apply,
            "corr-p1-cr",
            body="Task Outcome: COMPLETE\nVerdict: CHANGES_REQUESTED",
            idempotency_key="idem-p1-cr",
            hermes_home=tmp_path,
            now=102.0,
        )
        assert rec_cr is not None
        assert (
            bm.classify_mission_reply_posture(
                rec_cr.snapshot,
                safety_mode="worktree_auto_iterate",
                workflow_round=1,
                max_rounds=3,
            )
            == "authorized_worktree_apply"
        )
        # Same snapshot under read_only_default -> read_only_review (never authorized_worktree_apply)
        assert (
            bm.classify_mission_reply_posture(
                rec_cr.snapshot,
                safety_mode="read_only_default",
                workflow_round=1,
                max_rounds=3,
            )
            == "read_only_review"
        )
        # Same snapshot when per-correlation workflow_round hits max_rounds ceiling -> escalation_stop
        assert (
            bm.classify_mission_reply_posture(
                rec_cr.snapshot,
                safety_mode="worktree_auto_iterate",
                workflow_round=3,
                max_rounds=3,
            )
            == "escalation_stop"
        )
        bm.confirm_reply(sid_apply, "corr-p1-cr", idempotency_key="idem-p1-cr", hermes_home=tmp_path, now=103.0)

        # 2. Phase 1 APPROVED with Phase 2 pending -> continuation_dispatch_only
        bm.bind_request(sid_apply, "corr-p1-ok", phase_index=1, hermes_home=tmp_path, now=104.0)
        rec_p1_ok = bm.record_reply(
            sid_apply,
            "corr-p1-ok",
            body="Task Outcome: COMPLETE\nVerdict: APPROVED",
            idempotency_key="idem-p1-ok",
            hermes_home=tmp_path,
            now=105.0,
        )
        assert rec_p1_ok is not None
        assert (
            bm.classify_mission_reply_posture(
                rec_p1_ok.snapshot,
                safety_mode="worktree_auto_iterate",
                workflow_round=2,
                max_rounds=3,
            )
            == "continuation_dispatch_only"
        )
        bm.confirm_reply(sid_apply, "corr-p1-ok", idempotency_key="idem-p1-ok", hermes_home=tmp_path, now=106.0)

        # 3. Phase 2 APPROVED (all phases closed, mission complete) -> terminal_or_relay
        bm.bind_request(sid_apply, "corr-p2-ok", phase_index=2, hermes_home=tmp_path, now=107.0)
        rec_p2_ok = bm.record_reply(
            sid_apply,
            "corr-p2-ok",
            body="Task Outcome: COMPLETE\nVerdict: APPROVED",
            idempotency_key="idem-p2-ok",
            hermes_home=tmp_path,
            now=108.0,
        )
        assert rec_p2_ok is not None
        assert (
            bm.classify_mission_reply_posture(
                rec_p2_ok.snapshot,
                safety_mode="worktree_auto_iterate",
                workflow_round=1,
                max_rounds=3,
            )
            == "terminal_or_relay"
        )

        # 4. REJECTED: SCOPE_DRIFT -> escalation_stop
        sid_drift = "msn-posture-drift"
        bm.anchor_mission(
            sid_drift,
            origin_message_db_id=20,
            verbatim_content="Fix narrow typo only",
            phases_total=1,
            approved_scope_tier="BUGFIX_TRACK_B",
            hermes_home=tmp_path,
            now=200.0,
        )
        bm.bind_request(sid_drift, "corr-drift", phase_index=1, hermes_home=tmp_path, now=201.0)
        rec_drift = bm.record_reply(
            sid_drift,
            "corr-drift",
            body="Task Outcome: COMPLETE\nVerdict: REJECTED: SCOPE_DRIFT",
            idempotency_key="idem-drift",
            hermes_home=tmp_path,
            now=202.0,
        )
        assert rec_drift is not None
        assert (
            bm.classify_mission_reply_posture(
                rec_drift.snapshot,
                safety_mode="worktree_write",
                workflow_round=1,
                max_rounds=3,
            )
            == "escalation_stop"
        )

        # 5. Mission round budget exhausted with open phase -> escalation_stop
        sid_cap = "msn-posture-cap"
        bm.anchor_mission(
            sid_cap,
            origin_message_db_id=30,
            verbatim_content="1-round bounded task",
            phases_total=2,
            max_mission_rounds=1,
            hermes_home=tmp_path,
            now=300.0,
        )
        bm.bind_request(sid_cap, "corr-cap", phase_index=1, hermes_home=tmp_path, now=301.0)
        rec_cap = bm.record_reply(
            sid_cap,
            "corr-cap",
            body="Task Outcome: PARTIAL",
            idempotency_key="idem-cap",
            hermes_home=tmp_path,
            now=302.0,
        )
        assert rec_cap is not None
        assert (
            bm.classify_mission_reply_posture(
                rec_cap.snapshot,
                safety_mode="worktree_auto_iterate",
                workflow_round=1,
                max_rounds=3,
            )
            == "escalation_stop"
        )
