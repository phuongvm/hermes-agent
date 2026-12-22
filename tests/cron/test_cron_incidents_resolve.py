"""A successful run resolves the job's open incidents; the same error afterwards re-opens them.

The ledger only ever grew: a one-off failure (drift skip, provider outage) stayed ``detected``/``alerted``
after the job had been green for weeks, so ``hermes cron incidents`` listed 32 "open" incidents on an
install whose every job was healthy. ``resolved`` is auto and re-openable; ``closed`` is the operator's
ack and stays silent.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cron import incidents
import cron.scheduler as sched


def _point_db(monkeypatch, tmp_path):
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")
    return incidents


def test_successful_run_resolves_open_incidents_and_a_repeat_reopens_them(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    inc_id, _ = inc.upsert_incident("job-1", "provider 503")
    sched._mark_incident_alerted(inc_id)
    other_id, _ = inc.upsert_incident("job-2", "provider 503")

    content, *_ = sched._compose_run_delivery(
        {"id": "job-1", "name": "j1"}, success=True, error=None, final_response="all good", output_file=None)

    assert content == "all good"
    assert inc.get_incident(inc_id)["state"] == "resolved"
    assert inc.get_incident(inc_id)["closed_at"]
    assert inc.get_incident(other_id)["state"] == "detected"  # another job's incident is untouched
    assert inc.count_incidents("resolved") == 1

    same_id, reopened = inc.upsert_incident("job-1", "provider 503")
    assert same_id == inc_id and reopened is True
    assert inc.get_incident(inc_id)["state"] == "detected"
    assert inc.get_incident(inc_id)["closed_at"] is None


def test_operator_ack_survives_a_successful_run(monkeypatch, tmp_path):
    inc = _point_db(monkeypatch, tmp_path)
    inc_id, _ = inc.upsert_incident("job-1", "known flaky")
    inc.ack_incident(inc_id)

    assert inc.close_incidents_for_recovered_job("job-1") == 0
    assert inc.get_incident(inc_id)["state"] == "closed"
    _, reopened = inc.upsert_incident("job-1", "known flaky")
    assert reopened is False and inc.get_incident(inc_id)["state"] == "closed"


def test_clean_completed_delivered_or_suppressed_run_resolves_delivery_and_run_incidents(monkeypatch, tmp_path):
    """RCA-5: clean completed + delivered/suppressed run auto-resolves both run and delivery cron_incidents."""
    from types import SimpleNamespace
    from cron import jobs as cron_jobs
    from cron.scheduler_bookkeeping import finish_completed_run

    inc = _point_db(monkeypatch, tmp_path)
    with cron_jobs.use_cron_store(tmp_path):
        job = cron_jobs.create_job(prompt="p", schedule="every 5m", name="rca5-job")
        jid = job["id"]
        run_inc_id, _ = inc.upsert_incident(jid, "provider 503")
        dlv_inc_id, _ = inc.upsert_incident(
            jid, "delivery failed: buzz 502", failure_type=inc.DELIVERY_FAILURE_TYPE
        )
        sched._mark_incident_alerted(run_inc_id)
        sched._mark_incident_alerted(dlv_inc_id)

        # Suppressed clean run (e.g. [SILENT] / no delivery error) resolves both open incidents
        d_suppressed = SimpleNamespace(
            job=dict(job),
            success=True,
            error=None,
            delivery_error=None,
            should_deliver=False,
            unresolved_origin=False,
            blocked_config=False,
            incident_acked=False,
            failure_incident_id=None,
            delivery_recorded_by_queue=False,
        )
        monkeypatch.setattr(sched, "finish_execution", lambda *a, **kw: None)
        finish_completed_run(d_suppressed, None, "exec-suppressed")

        assert inc.get_incident(run_inc_id)["state"] == "resolved"
        assert inc.get_incident(dlv_inc_id)["state"] == "resolved"


def test_shutdown_interrupted_does_not_inflate_failure_streak_or_write_zero_byte_output(tmp_path):
    """RCA-2: real gateway shutdown interruption leaves failure_streak untouched and skips 0-byte .md files."""
    from cron import jobs as cron_jobs
    import cron.scheduler as sched

    with cron_jobs.use_cron_store(tmp_path):
        job = cron_jobs.create_job(prompt="p", schedule="every 5m", name="rca2-job")
        claimed = cron_jobs.claim_job_for_fire(job["id"], force=True, return_job=True)
        owner = claimed["fire_claim"]["by"]
        key = sched._inflight_key(job["id"])
        token = object()
        sched._running_job_ids.add(key)
        sched._running_fire_owners[key] = {token: (owner, tmp_path.resolve())}
        try:
            marked = sched.mark_running_jobs_interrupted(
                "Gateway shutdown (final-cleanup) killed the job's tool subprocess before the run finished."
            )
        finally:
            sched._running_job_ids.discard(key)
            sched._running_fire_owners.pop(key, None)
            sched._interrupted_job_ids.discard(token)
        assert marked == [job["id"]]
        after = cron_jobs.get_job(job["id"])
        assert after["failure_streak"] == 0
        assert after.get("last_failure") is None

        # Exact bare "interrupted" & explicit status="interrupted" also leave failure_streak untouched
        claimed2 = cron_jobs.claim_job_for_fire(job["id"], force=True, return_job=True)
        cron_jobs.mark_job_run(job["id"], False, "interrupted", expected_fire_owner=claimed2["fire_claim"]["by"])
        assert cron_jobs.get_job(job["id"])["failure_streak"] == 0

        # Empty output must not create a 0-byte .md stub file
        assert cron_jobs.save_job_output(job["id"], "") is None
        out_dir = tmp_path / "cron" / "output" / job["id"]
        assert not out_dir.exists() or list(out_dir.glob("*.md")) == []
