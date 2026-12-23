"""Regression tests for ``no_agent=True`` durable delivery queue admission and transient 502 retry.

Covers incident ``3f761aa16198`` / ``ce47db2d27e94972bd9fd1cbfa2c098c``:
1. ``no_agent=True`` cron deliveries enter ``cron.delivery_queue`` (``deliveries.db``) and drain
   inline when appropriate so direct/sync/headless callers still deliver without an external drain,
   while gateway-hosted runs record their durable delivery row.
2. When every target fails with a provably pre-storage / never-sent transient transport error
   (e.g. Buzz relay HTTP 502/503/530, connection refused, DNS failure with no receipt and no
   timeout), ``delivery_queue.drain`` re-queues the row with exponential backoff instead of
   terminalizing ``status='failed'`` one-shot.
3. Ambiguous errors (HTTP 504/500, timeouts, partial sends) and permanent errors fail closed on
   the first attempt so messages are never duplicated, and exhausted transient retries settle to
   ``delivery_failed`` + failure notice once.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import threading
from unittest.mock import AsyncMock

import pytest

from cron import delivery_queue, executions, jobs, scheduler
from gateway.config import Platform, PlatformConfig
from gateway.outbound.senders import _plugin_standalone_sender
import sys

_PRIMARY_CHANNEL = "451d20cd-4c34-42a0-be3e-e3172ec0bc1f"
_ALERTS_CHANNEL = "99a15dd8-a684-4d66-8e66-bd388fc07cc0"

_PROD_502_STDERR = json.dumps(
    {
        "error": "delivery_unknown",
        "message": (
            "delivery unknown: stored event (kind 9) outcome unknown after all attempts: "
            "relay error 502: error code: 502"
        ),
    }
)

_AMBIGUOUS_504_STDERR = json.dumps(
    {
        "error": "delivery_unknown",
        "message": (
            "delivery unknown: stored event (kind 9) outcome unknown after all attempts: "
            "relay error 504: Gateway Timeout"
        ),
    }
)


@pytest.fixture
def buzz_cron_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with Buzz configured and a Python ``no_agent=True`` script."""
    home = tmp_path / "hermes-home"
    (home / "cron").mkdir(parents=True)
    (home / "scripts").mkdir(parents=True)
    fake_cli = tmp_path / "buzz-cli"
    fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")

    (home / "config.yaml").write_text(
        "cron:\n"
        "  wrap_response: false\n"
        "platforms:\n"
        "  buzz:\n"
        "    enabled: true\n"
        "    extra:\n"
        "      relay_url: https://relay.buzz.example\n"
        f"      cli_path: {json.dumps(str(fake_cli))}\n",
        encoding="utf-8",
    )
    (home / "scripts" / "remind.py").write_text(
        'print("Nhac dang ky tam tru hom nay")\n',
        encoding="utf-8",
    )

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("BUZZ_RELAY_URL", "https://relay.buzz.example")
    monkeypatch.setenv("BUZZ_PRIVATE_KEY", "a" * 64)
    monkeypatch.setenv("BUZZ_CLI_PATH", str(fake_cli))

    monkeypatch.setattr(jobs, "HERMES_DIR", home)
    monkeypatch.setattr(jobs, "CRON_DIR", home / "cron")
    monkeypatch.setattr(jobs, "JOBS_FILE", home / "cron" / "jobs.json")
    monkeypatch.setattr(jobs, "OUTPUT_DIR", home / "cron" / "output")
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", home / "cron" / "executions.db")
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", home / "cron" / "deliveries.db")
    monkeypatch.setattr(delivery_queue, "_ACTIVE_DELIVERIES", set())
    monkeypatch.setattr(scheduler, "_hermes_home", home)
    monkeypatch.setattr(scheduler, "_sweep_mcp_orphans", lambda: None)
    scheduler._running_job_ids.clear()

    import gateway.platform_registry as reg
    import hermes_cli.plugins as hp

    if reg.platform_registry.get("buzz") is None:
        hp.discover_plugins()
    sender, _err = _plugin_standalone_sender("buzz")
    assert sender is not None
    buzz_mod = sys.modules[sender.__module__]

    return home, buzz_mod


def test_gateway_no_agent_buzz_502_queues_and_retries_durably_until_recovered(
    buzz_cron_home, monkeypatch
):
    _home, buzz_mod = buzz_cron_home
    base_now = datetime(2026, 12, 21, 2, 0, 15, tzinfo=timezone.utc)
    clock = {"now": base_now}
    monkeypatch.setattr(delivery_queue, "_hermes_now", lambda: clock["now"])

    calls: list[list[str]] = []

    async def fake_exec(cli_path, args, **_kwargs):
        calls.append(list(args))
        if len(calls) == 1:
            return (2, "", _PROD_502_STDERR)
        return (0, json.dumps({"accepted": True, "event_id": "evt-recovered-200"}), "")

    monkeypatch.setattr(buzz_mod, "_exec_buzz", fake_exec)

    job = jobs.create_job(
        prompt=None,
        schedule="every 1d",
        name="nhac-dang-ky-tam-tru",
        script="remind.py",
        no_agent=True,
        deliver=f"buzz:{_PRIMARY_CHANNEL}",
        failure_deliver=f"buzz:{_ALERTS_CHANNEL}",
    )
    claimed = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    assert isinstance(claimed, dict)

    assert scheduler.run_one_job(claimed, adapters={}, loop=None) is True

    exec_row = executions.latest_execution(job["id"])
    assert exec_row is not None
    exec_id = exec_row["id"]

    # 1. Primary execution row MUST exist in deliveries.db as pending with backoff, not 0 rows or failed.
    queued_row = delivery_queue.get_status(exec_id)
    assert queued_row is not None, "no_agent=True bypassed cron.delivery_queue.enqueue"
    assert queued_row["status"] == "pending"
    assert int(queued_row.get("retry_count") or 0) == 1
    assert queued_row.get("next_retry_at")
    assert delivery_queue.get_status(f"{exec_id}:delivery-failure") is None

    # 2. Job & ledger reflect queued delivery while retry is pending (never premature delivery_failed).
    saved_mid = jobs.get_job(job["id"])
    assert saved_mid is not None
    assert saved_mid["last_status"] == "delivery_queued"
    assert saved_mid.get("last_delivery_error") is None
    assert exec_row["status"] == "completed"
    assert exec_row["delivery_outcome"] == "queued"

    # 3. Before backoff elapses, drain claims nothing (no hot-loop hammering).
    clock["now"] = base_now + timedelta(seconds=5)
    assert scheduler.drain_delivery_queue(adapters={}, loop=None) == 0
    assert len(calls) == 1

    # 4. Once backoff elapses, gateway housekeeping drain retries and settles everything green.
    clock["now"] = base_now + timedelta(minutes=2)
    assert scheduler.drain_delivery_queue(adapters={}, loop=None) == 1
    assert len(calls) == 2

    settled_queue = delivery_queue.get_status(exec_id)
    assert settled_queue is not None and settled_queue["status"] == "delivered"
    saved_final = jobs.get_job(job["id"])
    assert saved_final is not None
    assert saved_final["last_status"] == "ok"
    assert saved_final.get("last_delivery_error") is None
    exec_final = executions.get_execution(exec_id)
    assert exec_final is not None and exec_final["delivery_outcome"] == "delivered"


def test_live_buzz_adapter_502_plus_standalone_502_requeues_durably(
    buzz_cron_home, monkeypatch
):
    home, buzz_mod = buzz_cron_home
    base_now = datetime(2026, 12, 21, 2, 0, 15, tzinfo=timezone.utc)
    clock = {"now": base_now}
    monkeypatch.setattr(delivery_queue, "_hermes_now", lambda: clock["now"])

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    try:
        live_buzz = buzz_mod.BuzzAdapter(
            PlatformConfig(
                enabled=True,
                extra={
                    "relay_url": "https://relay.buzz.example",
                    "cli_path": str(home.parent / "buzz-cli"),
                },
            )
        )
        live_buzz._private_key = "a" * 64
        live_buzz._self_pubkey = "b" * 64

        outage = {"active": True}

        async def fake_exec(cli_path, args, **_kwargs):
            if outage["active"]:
                return (2, "", _PROD_502_STDERR)
            return (0, json.dumps({"accepted": True, "event_id": "evt-live-200"}), "")

        monkeypatch.setattr(buzz_mod, "_exec_buzz", fake_exec)
        adapters = {Platform("buzz"): live_buzz}

        job = jobs.create_job(
            prompt=None,
            schedule="every 1d",
            name="live-buzz-script",
            script="remind.py",
            no_agent=True,
            deliver=f"buzz:{_PRIMARY_CHANNEL}",
        )
        claimed = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
        assert isinstance(claimed, dict)

        assert scheduler.run_one_job(claimed, adapters=adapters, loop=loop) is True

        exec_row = executions.latest_execution(job["id"])
        assert exec_row is not None
        queued_row = delivery_queue.get_status(exec_row["id"])
        assert queued_row is not None and queued_row["status"] == "pending"
        assert jobs.get_job(job["id"])["last_status"] == "delivery_queued"

        outage["active"] = False
        clock["now"] = base_now + timedelta(minutes=2)
        assert scheduler.drain_delivery_queue(adapters=adapters, loop=loop) == 1

        assert delivery_queue.get_status(exec_row["id"])["status"] == "delivered"
        assert jobs.get_job(job["id"])["last_status"] == "ok"
        assert executions.get_execution(exec_row["id"])["delivery_outcome"] == "delivered"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=2)
        loop.close()


def test_ambiguous_buzz_504_fails_closed_without_duplicate_retry(
    buzz_cron_home, monkeypatch
):
    _home, buzz_mod = buzz_cron_home
    base_now = datetime(2026, 12, 21, 2, 0, 15, tzinfo=timezone.utc)
    monkeypatch.setattr(delivery_queue, "_hermes_now", lambda: base_now)
    exec_mock = AsyncMock(return_value=(2, "", _AMBIGUOUS_504_STDERR))
    monkeypatch.setattr(buzz_mod, "_exec_buzz", exec_mock)

    job = jobs.create_job(
        prompt=None,
        schedule="every 1d",
        name="ambiguous-504",
        script="remind.py",
        no_agent=True,
        deliver=f"buzz:{_PRIMARY_CHANNEL}",
    )
    claimed = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    assert isinstance(claimed, dict)

    assert scheduler.run_one_job(claimed, adapters={}, loop=None) is True

    exec_row = executions.latest_execution(job["id"])
    assert exec_row is not None
    queued_row = delivery_queue.get_status(exec_row["id"])
    assert queued_row is not None and queued_row["status"] == "failed"
    assert jobs.get_job(job["id"])["last_status"] == "delivery_failed"
    assert executions.get_execution(exec_row["id"])["delivery_outcome"] == "failed"
    assert exec_mock.await_count == 1


def test_transient_502_exhausting_retry_budget_terminalizes_failed_and_notifies_once(
    buzz_cron_home, monkeypatch
):
    _home, buzz_mod = buzz_cron_home
    base_now = datetime(2026, 12, 21, 2, 0, 15, tzinfo=timezone.utc)
    clock = {"now": base_now}
    monkeypatch.setattr(delivery_queue, "_hermes_now", lambda: clock["now"])
    monkeypatch.setattr(delivery_queue, "MAX_TRANSIENT_DELIVERY_RETRIES", 2, raising=False)
    monkeypatch.setattr(delivery_queue, "TRANSIENT_RETRY_BACKOFF_SECONDS", (10.0, 20.0), raising=False)

    sent_channels: list[str] = []

    async def fake_exec(cli_path, args, **_kwargs):
        ch_idx = args.index("--channel") + 1
        channel = args[ch_idx]
        sent_channels.append(channel)
        if channel == _ALERTS_CHANNEL:
            return (0, json.dumps({"accepted": True, "event_id": "evt-alert-1"}), "")
        return (2, "", _PROD_502_STDERR)

    monkeypatch.setattr(buzz_mod, "_exec_buzz", fake_exec)

    job = jobs.create_job(
        prompt=None,
        schedule="every 1d",
        name="exhaust-502",
        script="remind.py",
        no_agent=True,
        deliver=f"buzz:{_PRIMARY_CHANNEL}",
        failure_deliver=f"buzz:{_ALERTS_CHANNEL}",
    )
    claimed = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    assert isinstance(claimed, dict)

    # Initial attempt -> retry_count = 1 (pending)
    assert scheduler.run_one_job(claimed, adapters={}, loop=None) is True
    exec_id = executions.latest_execution(job["id"])["id"]
    assert delivery_queue.get_status(exec_id)["status"] == "pending"

    # Retry 1 -> retry_count = 2 (pending)
    clock["now"] = base_now + timedelta(seconds=15)
    assert scheduler.drain_delivery_queue(adapters={}, loop=None) == 1
    assert delivery_queue.get_status(exec_id)["status"] == "pending"

    # Retry 2 -> budget (2) exhausted -> terminalizes failed & drains failure notice in same pass
    clock["now"] = base_now + timedelta(seconds=45)
    assert scheduler.drain_delivery_queue(adapters={}, loop=None) == 2
    assert delivery_queue.get_status(exec_id)["status"] == "failed"
    assert jobs.get_job(job["id"])["last_status"] == "delivery_failed"
    assert executions.get_execution(exec_id)["delivery_outcome"] == "failed"

    notice_row = delivery_queue.get_status(f"{exec_id}:delivery-failure")
    assert notice_row is not None and notice_row["status"] == "delivered"
    assert scheduler.drain_delivery_queue(adapters={}, loop=None) == 0
    assert sent_channels == [_PRIMARY_CHANNEL, _PRIMARY_CHANNEL, _PRIMARY_CHANNEL, _ALERTS_CHANNEL]


def test_headless_gatewayless_no_agent_tick_retries_queued_502_on_next_tick(
    buzz_cron_home, monkeypatch
):
    _home, buzz_mod = buzz_cron_home
    from cron import scheduler_authority

    base_now = datetime(2026, 12, 21, 2, 0, 15, tzinfo=timezone.utc)
    clock = {"now": base_now}
    monkeypatch.setattr(delivery_queue, "_hermes_now", lambda: clock["now"])
    monkeypatch.setattr(
        scheduler_authority, "reconcile_pending", lambda *, allow_connect=True: None
    )

    outage = {"active": True}

    async def fake_exec(cli_path, args, **_kwargs):
        if outage["active"]:
            return (2, "", _PROD_502_STDERR)
        return (0, json.dumps({"accepted": True, "event_id": "evt-headless-200"}), "")

    monkeypatch.setattr(buzz_mod, "_exec_buzz", fake_exec)

    job = jobs.create_job(
        prompt=None,
        schedule="every 1h",
        name="headless-buzz",
        script="remind.py",
        no_agent=True,
        deliver=f"buzz:{_PRIMARY_CHANNEL}",
    )
    stored = jobs.load_jobs()
    stored[0]["next_run_at"] = (jobs._hermes_now() - timedelta(minutes=1)).replace(microsecond=0).isoformat()
    jobs.save_jobs(stored)

    assert scheduler.tick(verbose=False, headless=True) == 1
    exec_id = executions.latest_execution(job["id"])["id"]
    assert delivery_queue.get_status(exec_id)["status"] == "pending"
    assert jobs.get_job(job["id"])["last_status"] == "delivery_queued"

    # Next headless crontab tick after backoff drains deliveries.db even with no due jobs!
    outage["active"] = False
    clock["now"] = base_now + timedelta(minutes=2)
    assert scheduler.tick(verbose=False, headless=True) == 0
    assert delivery_queue.get_status(exec_id)["status"] == "delivered"
    assert jobs.get_job(job["id"])["last_status"] == "ok"
    assert executions.get_execution(exec_id)["delivery_outcome"] == "delivered"


def test_headless_tick_leaves_pending_agent_deliveries_untouched_while_retrying_no_agent(
    buzz_cron_home, monkeypatch
):
    """A headless crontab tick has no live gateway relay/E2EE adapters: it must retry due
    ``no_agent=True`` rows without stealing pending ``no_agent=False`` rows queued for the gateway."""
    _home, buzz_mod = buzz_cron_home
    from cron import scheduler_authority

    base_now = datetime(2026, 12, 21, 2, 0, 15, tzinfo=timezone.utc)
    clock = {"now": base_now}
    monkeypatch.setattr(delivery_queue, "_hermes_now", lambda: clock["now"])
    monkeypatch.setattr(
        scheduler_authority, "reconcile_pending", lambda *, allow_connect=True: None
    )

    sent_channels: list[str] = []
    outage = {"active": True}

    async def fake_exec(cli_path, args, **_kwargs):
        channel = args[args.index("--channel") + 1]
        sent_channels.append(channel)
        if outage["active"]:
            return (2, "", _PROD_502_STDERR)
        return (0, json.dumps({"accepted": True, "event_id": "evt-no-agent-only"}), "")

    monkeypatch.setattr(buzz_mod, "_exec_buzz", fake_exec)

    # Pre-queued agent delivery waiting for the live gateway's adapters.
    delivery_queue.enqueue(
        "exec-agent-pending",
        {"id": "agent-job", "name": "agent-brief", "no_agent": False, "deliver": f"buzz:{_ALERTS_CHANNEL}"},
        "agent report awaiting live gateway",
    )
    # Also test legacy/implicit agent row where no_agent key is omitted.
    delivery_queue.enqueue(
        "exec-agent-implicit",
        {"id": "agent-job-2", "name": "agent-brief-2", "deliver": f"buzz:{_ALERTS_CHANNEL}"},
        "implicit agent report awaiting live gateway",
    )

    job = jobs.create_job(
        prompt=None,
        schedule="every 1h",
        name="headless-no-agent-only",
        script="remind.py",
        no_agent=True,
        deliver=f"buzz:{_PRIMARY_CHANNEL}",
    )
    stored = jobs.load_jobs()
    stored[0]["next_run_at"] = (jobs._hermes_now() - timedelta(minutes=1)).replace(microsecond=0).isoformat()
    jobs.save_jobs(stored)

    assert scheduler.tick(verbose=False, headless=True) == 1
    exec_id = executions.latest_execution(job["id"])["id"]
    assert delivery_queue.get_status(exec_id)["status"] == "pending"
    assert delivery_queue.get_status("exec-agent-pending")["status"] == "pending"
    assert delivery_queue.get_status("exec-agent-implicit")["status"] == "pending"
    assert sent_channels == [_PRIMARY_CHANNEL]

    outage["active"] = False
    clock["now"] = base_now + timedelta(minutes=2)
    assert scheduler.tick(verbose=False, headless=True) == 0

    assert delivery_queue.get_status(exec_id)["status"] == "delivered"
    assert jobs.get_job(job["id"])["last_status"] == "ok"
    assert delivery_queue.get_status("exec-agent-pending")["status"] == "pending"
    assert delivery_queue.get_status("exec-agent-implicit")["status"] == "pending"
    assert sent_channels == [_PRIMARY_CHANNEL, _PRIMARY_CHANNEL]


def test_delivered_no_agent_run_after_prior_queued_run_clears_stale_last_delivery_queued(
    buzz_cron_home, monkeypatch
):
    """If a prior run left ``last_delivery_queued`` in ``jobs.json`` (or on a fresh dict without it),
    a subsequent ``no_agent=True`` run that delivers inline must clear it and book ``last_status='ok'``,
    never mis-book the delivered run as ``delivery_queued``."""
    _home, buzz_mod = buzz_cron_home
    base_now = datetime(2026, 12, 21, 2, 0, 15, tzinfo=timezone.utc)
    clock = {"now": base_now}
    monkeypatch.setattr(delivery_queue, "_hermes_now", lambda: clock["now"])

    outage = {"active": True}

    async def fake_exec(cli_path, args, **_kwargs):
        if outage["active"]:
            return (2, "", _PROD_502_STDERR)
        return (0, json.dumps({"accepted": True, "event_id": "evt-run2-ok"}), "")

    monkeypatch.setattr(buzz_mod, "_exec_buzz", fake_exec)

    job = jobs.create_job(
        prompt=None,
        schedule="every 1d",
        name="stale-queued-guard",
        script="remind.py",
        no_agent=True,
        deliver=f"buzz:{_PRIMARY_CHANNEL}",
    )

    # Run 1 hits Buzz 502 and leaves last_delivery_queued in jobs.json.
    claimed_1 = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    assert scheduler.run_one_job(claimed_1, adapters={}, loop=None) is True
    exec_1 = executions.latest_execution(job["id"])["id"]
    jobs.update_job(
        job["id"],
        {"last_delivery_queued": {"canonical": {"status": "pending", "execution_id": exec_1}}},
    )
    assert jobs.get_job(job["id"])["last_status"] == "delivery_queued"

    # Run 2 fires before Run 1's retry drains (and even if caller snapshot lacked last_delivery_queued)
    # while Buzz is now healthy (200 OK).
    outage["active"] = False
    claimed_2 = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    claimed_2.pop("last_delivery_queued", None)
    assert scheduler.run_one_job(claimed_2, adapters={}, loop=None) is True

    exec_2_row = executions.latest_execution(job["id"])
    assert exec_2_row is not None and exec_2_row["id"] != exec_1
    assert exec_2_row["delivery_outcome"] == "delivered"

    saved_after_run2 = jobs.get_job(job["id"])
    assert saved_after_run2 is not None
    assert saved_after_run2["last_status"] == "ok"
    assert saved_after_run2.get("last_delivery_queued") is None


def test_queued_buzz_delivery_disables_inline_retry_multiplication_while_direct_keeps_inline_retry(
    buzz_cron_home, monkeypatch
):
    """Option A reconciliation: queued delivery_queue drains must execute 1 Buzz attempt per drain
    pass (0 inline sleeps, preventing 3 inline x 12 queued = 36 retry amplification and keeping
    504 fail-closed), while direct ``_deliver_result`` callers keep bounded inline Buzz retries."""
    from cron import scheduler_delivery as sd

    _home, buzz_mod = buzz_cron_home
    base_now = datetime(2026, 12, 23, 14, 0, 0, tzinfo=timezone.utc)
    clock = {"now": base_now}
    monkeypatch.setattr(delivery_queue, "_hermes_now", lambda: clock["now"])

    sleeps: list[float] = []
    monkeypatch.setattr(sd, "_buzz_monotonic", lambda: 0.0)
    monkeypatch.setattr(sd, "_buzz_sleep", lambda secs: sleeps.append(secs))

    queued_calls: list[list[str]] = []
    outage = {"active": True}

    async def fake_queued_exec(cli_path, args, **_kwargs):
        queued_calls.append(list(args))
        if outage["active"]:
            return (2, "", _PROD_502_STDERR)
        return (0, json.dumps({"accepted": True, "event_id": "evt-opt-a-ok"}), "")

    monkeypatch.setattr(buzz_mod, "_exec_buzz", fake_queued_exec)

    job = jobs.create_job(
        prompt=None,
        schedule="every 1h",
        name="option-a-no-multiply",
        script="remind.py",
        no_agent=True,
        deliver=f"buzz:{_PRIMARY_CHANNEL}",
    )
    claimed = jobs.claim_job_for_fire(job["id"], return_job=True, force=True)
    assert scheduler.run_one_job(claimed, adapters={}, loop=None) is True

    exec_id = executions.latest_execution(job["id"])["id"]
    assert len(queued_calls) == 1
    assert sleeps == []
    row_1 = delivery_queue.get_status(exec_id)
    assert row_1 is not None and row_1["status"] == "pending" and row_1["retry_count"] == 1

    clock["now"] = base_now + timedelta(minutes=2)
    assert scheduler.drain_delivery_queue({}, None) == 1
    assert len(queued_calls) == 2
    assert sleeps == []
    row_2 = delivery_queue.get_status(exec_id)
    assert row_2 is not None and row_2["status"] == "pending" and row_2["retry_count"] == 2

    outage["active"] = False
    clock["now"] = base_now + timedelta(minutes=10)
    assert scheduler.drain_delivery_queue({}, None) == 1
    assert len(queued_calls) == 3
    assert sleeps == []
    assert delivery_queue.get_status(exec_id)["status"] == "delivered"
    assert jobs.get_job(job["id"])["last_status"] == "ok"

    # Direct _deliver_result callers (allow_inline_retry=True default) retain 9e026b37d4d inline retry.
    direct_calls: list[list[str]] = []

    async def fake_direct_exec(cli_path, args, **_kwargs):
        direct_calls.append(list(args))
        if len(direct_calls) == 1:
            return (2, "", _PROD_502_STDERR)
        return (0, json.dumps({"accepted": True, "event_id": "evt-direct-ok"}), "")

    monkeypatch.setattr(buzz_mod, "_exec_buzz", fake_direct_exec)
    direct_job = {
        "id": "direct-buzz-caller",
        "name": "Direct Buzz Caller",
        "deliver": f"buzz:{_PRIMARY_CHANNEL}",
    }
    direct_err = sd._deliver_result(direct_job, "direct buzz payload", adapters=None, loop=None)
    assert direct_err is None
    assert len(direct_calls) == 2
    assert sleeps == [sd.BUZZ_TRANSIENT_BACKOFF_SECONDS[0]]
