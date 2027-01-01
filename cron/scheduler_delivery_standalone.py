"""Cron's standalone delivery lane: the out-of-process send for a target the live adapter did not
deliver, and the delivery-ledger hand-off for a payload both lanes failed (#125363, #127187).

Split out of ``cron.scheduler_delivery``, which imports these names and remains the seam: its
``_deliver_standalone`` reads them as module globals, and this module reads the facade's
``_get_standalone_send_timeout`` late-bound, so patching ``cron.scheduler_delivery`` still works.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import functools
import logging
import os
import re
from typing import TYPE_CHECKING, Any, Optional

from gateway.session_context import mask_session_context
from hermes_cli import profiles
from hermes_constants import get_hermes_home, get_routing_process_hermes_home

if TYPE_CHECKING:
    from cron.scheduler_delivery import _TargetDelivery

logger = logging.getLogger("cron.scheduler")

# Live-lane rejections an adapter returns BEFORE sending anything (no client while it rebuilds): the
# only ones whose ``retryable`` proves the chat has nothing yet. ``SendResult.retryable`` alone means
# "can try again" and is also set after a failed POST that may have landed (Teams,
# Slack), so it never licenses a full replay by itself.
_PRE_SEND_LIVE_REJECTIONS = frozenset({"Not connected"})

_TRANSIENT_PRE_SEND_ERROR_RE = re.compile(
    r"(?:\brelay error (?:429|502|503|530)\b|\berror code:\s*(?:429|502|503|530)\b"
    r"|\bhttp(?: status)?\s*(?:429|502|503|530)\b|\((?:429|502|503|530)\):"
    r"|\bconnection refused\b|\beconnrefused\b|\ball connection attempts failed\b"
    r"|\bconnect(?:ion)?\s*timeout(?:error)?\b|\bpool\s*timeout\b|\bconnecterror\b"
    r"|\bclientconnector(?:dns)?error\b|\bclientproxyconnectionerror\b"
    r"|\bfailed to lookup address information\b|\bname or service not known\b"
    r"|\bnodename nor servname provided\b|\btemporary failure in name resolution\b"
    r"|\bdns (?:error|lookup failed|resolution failed)\b|\bno such host\b|\bgetaddrinfo failed\b)",
    re.IGNORECASE,
)


def _is_transient_pre_send_error(error_text: Optional[str]) -> bool:
    """True when *error_text* names a transient edge/transport failure with no post-write timeout."""
    if not error_text:
        return False
    lowered = error_text.lower()
    if ("timed out" in lowered or "timeout" in lowered) and not any(
        token in lowered
        for token in (
            "connecttimeout", "connect timeout", "connectiontimeout",
            "connection timeout", "pooltimeout", "pool timeout",
        )
    ):
        return False
    return bool(_TRANSIENT_PRE_SEND_ERROR_RE.search(error_text))


def _live_rejection_proved_unsent(t: _TargetDelivery) -> bool:
    """True when the live lane did not run or its rejection proves nothing reached/stored remotely."""
    if not t.live_adapter_ready:
        return True
    from gateway.delivery_ledger import is_reconnect_only

    return is_reconnect_only(t.live_error) or (
        t.live_retryable is True
        and (t.live_error in _PRE_SEND_LIVE_REJECTIONS or _is_transient_pre_send_error(t.live_error))
    )


def _note_transient_unsent(t: _TargetDelivery, err: Optional[str], queued_for_reconnect: bool) -> bool:
    """Stamp ``t.transient_unsent`` when standalone proved nothing left on a transient outage."""
    t.transient_unsent = (
        not queued_for_reconnect
        and _live_rejection_proved_unsent(t)
        and _is_transient_pre_send_error(err)
    )
    return queued_for_reconnect


def _sync_worker_queued_receipt(job: dict, external_execution: str, delivery_status: Optional[dict]) -> None:
    """Refresh ``last_delivery_queued`` after an external worker's queue wait returns."""
    from cron.jobs import get_job

    queued = (get_job(job["id"]) or {}).get("last_delivery_queued")
    if not queued and delivery_status and delivery_status["status"] in ("pending", "delivering"):
        queued = {"canonical": {"status": delivery_status["status"], "execution_id": external_execution}}
    job["last_delivery_queued"] = queued


def _try_enqueue_external_worker_delivery(
    job: dict, content: str, targets: list, adapters: Any, *, for_failure: bool,
) -> tuple[bool, Optional[str]]:
    """Hand an external worker's non-local send back through ``cron.delivery_queue``.

    Restart-safe workers have no live gateway adapters: hand the send back through a durable queue
    so the current or replacement gateway performs it with relay/E2EE parity. The execution id is
    the idempotency key (the queue never retries an uncertain claimed send). Match on THIS job's
    own attempt: a worker's script may dispatch another job in-process (``hermes cron run``), and
    that nested delivery must not be keyed under the outer execution id.
    """
    external_execution = os.environ.get("_HERMES_CRON_EXTERNAL_WORKER", "")
    local_platforms = (_delivery.BOT_CHAT_PLATFORM, _delivery.ROOM_PLATFORM, _delivery._inbox.INBOX_PLATFORM)
    if not (
        external_execution
        and adapters is None
        and external_execution == str(job.get("execution_id") or "")
        and any(target["platform"] not in local_platforms for target in targets)
    ):
        return False, None
    from cron.delivery_queue import enqueue_worker_delivery, get_status

    _delivery._record_delivery_verification(job, [])
    error = enqueue_worker_delivery(
        external_execution, job, content, for_failure=for_failure, target_count=len(targets))
    delivery_status = get_status(external_execution)
    if delivery_status and delivery_status["status"] == "suppressed":
        job["_notification_all_targets_suppressed"] = True
    _sync_worker_queued_receipt(job, external_execution, delivery_status)
    return True, error


def _stamp_transient_retryable(
    job: dict, *, delivery_errors: list, reached: int, skipped: list,
    total_targets: int, suppressed_targets: int, transient_unsent_targets: int,
) -> None:
    """Mark *job* retryable in ``deliveries.db`` iff zero targets received anything and all failed pre-send."""
    active_targets = total_targets - suppressed_targets
    job["_delivery_reached_none"] = bool(delivery_errors) and not reached
    job["_delivery_transient_retryable"] = (
        bool(delivery_errors) and not reached and not skipped
        and active_targets > 0 and transient_unsent_targets == active_targets
    )


def _deliver_buzz_live_with_retry(
    t: _TargetDelivery, cleaned_text: str, media_files: list, *, target_errors: list,
    delivery_errors: list, unverified_targets: list,
) -> bool:
    """Run bounded live-adapter Buzz retries (<= 2 retries within <= 15m freshness ceiling)."""
    delivery_start = _delivery._buzz_monotonic()
    retries = 0
    while True:
        t.live_retryable = None
        t.live_error = None
        attempt_errors: list = []
        attempt_delivery_errors: list = []
        attempt_unverified: list = []
        delivered = _delivery._deliver_via_live_adapter(
            t, cleaned_text, media_files, target_errors=attempt_errors,
            delivery_errors=attempt_delivery_errors, unverified_targets=attempt_unverified)
        if delivered:
            target_errors.clear()
            delivery_errors.extend(e for e in attempt_delivery_errors if e not in delivery_errors)
            unverified_targets.extend(u for u in attempt_unverified if u not in unverified_targets)
            return True
        target_errors[:] = attempt_errors
        if t.live_retryable is not True or retries >= _delivery.BUZZ_TRANSIENT_MAX_RETRIES:
            delivery_errors.extend(e for e in attempt_delivery_errors if e not in delivery_errors)
            unverified_targets.extend(u for u in attempt_unverified if u not in unverified_targets)
            return False
        backoff = _delivery.BUZZ_TRANSIENT_BACKOFF_SECONDS
        delay = backoff[min(retries, len(backoff) - 1)]
        if (_delivery._buzz_monotonic() - delivery_start) + delay > _delivery.BUZZ_FRESHNESS_WINDOW_SECONDS:
            logger.warning(
                "Job '%s': stopping Buzz transient retry for %s (exceeds %.0fs freshness window)",
                t.job["id"], t.where, _delivery.BUZZ_FRESHNESS_WINDOW_SECONDS,
            )
            delivery_errors.extend(e for e in attempt_delivery_errors if e not in delivery_errors)
            unverified_targets.extend(u for u in attempt_unverified if u not in unverified_targets)
            return False
        _delivery._buzz_sleep(delay)
        retries += 1


@mask_session_context()
def _standalone_send(
    t: _TargetDelivery, content: str, media_files: list) -> tuple[Any, Optional[str]]:
    """Run the standalone sender for one target: ``(result, None)`` or ``(None, error)`` (already
    logged — WARNING for a shutdown race, ERROR with traceback otherwise). A timeout also sets
    ``t.standalone_in_flight``: the dispatch shield keeps a timed-out send un-cancelled, so the
    payload may STILL be delivered and the caller must not queue it for redelivery (a replay
    would duplicate it)."""
    from gateway.outbound.send import _send_pinned_to_platform
    job = t.job
    shutdown_msg = f"delivery to {t.where} skipped — interpreter is shutting down"

    send_timeout = _script._media_scaled_timeout(base_timeout := _delivery._get_standalone_send_timeout(), media_files)

    async def _send():
        # The bound lives inside the coroutine: the running-loop fallback below closes ``coro``
        # unstarted, and a wait_for wrapper created out here would be left never awaited.
        # notify: the live lane's metadata["notify"] (cron.delivery.notify), so a brief rings either way.
        return await asyncio.wait_for(_send_pinned_to_platform(
            t.platform, t.pconfig, t.chat_id, content, thread_id=t.thread_id,
            media_files=media_files, notify=t.notify_delivery, force_document=t.force_document,
            job_id=job["id"],
            # As the live lane: the run's own session, so a channel keeping a transcript per delivery links it.
            **({"session_id": t.run_session_id} if t.run_session_id else {})),
            timeout=send_timeout)

    def _warned(msg: str) -> tuple[None, str]:
        logger.warning("Job '%s': %s", job["id"], msg)
        return None, msg

    def _failed(e) -> tuple[None, str]:
        msg = f"delivery to {t.where} failed: {e}"
        logger.error("Job '%s': %s", job["id"], msg, exc_info=e)
        # An exception escaping the sender says nothing about what already went out, unless it
        # proves the request never left.
        from gateway.platforms._shared import request_never_left
        t.standalone_in_flight = t.standalone_in_flight or not request_never_left(e)
        return None, msg

    def _in_flight(seconds: float) -> tuple[None, str]:
        # The send may still complete on the gateway loop (the dispatch shield keeps an in-flight
        # send un-cancelled); the run is released instead of waiting on it unbounded (#115469).
        msg = (f"standalone send to {t.where} timed out after {seconds:g}s "
               "(the send may still be in flight)")
        logger.error("Job '%s': %s", job["id"], msg)
        t.standalone_in_flight = True
        return None, msg

    # Interpreter finalizing (SIGTERM/restart/OOM): asyncio.run and a fresh ThreadPoolExecutor both
    # raise "cannot schedule new futures after interpreter shutdown" — warn, not ERROR traceback.
    if _sched._interpreter_shutting_down():
        return _warned(shutdown_msg)
    # The live lane failed closed on an empty payload; standalone senders don't (Telegram returns
    # success=True for empty content WITHOUT an API call) — a phantom delivery would result.
    if not content.strip() and not media_files:
        return _warned(f"standalone send skipped (empty text and no media) for {t.where}")
    coro = _send()
    try:
        return asyncio.run(coro), None
    except TimeoutError:
        return _in_flight(send_timeout)
    except RuntimeError as run_err:
        # asyncio.run() refuses inside a running loop; close the unstarted coro, retry in a thread.
        coro.close()
        if _sched._interpreter_shutting_down(run_err):
            return _warned(shutdown_msg)
        # The fallback can itself raise (SMTP, result timeout); catch it or remaining targets skip.
        try:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                # A fresh thread does NOT inherit the profile ContextVars (home override + secret
                # scope); run in the active context or the sender reads the default bot token.
                return pool.submit(contextvars.copy_context().run, asyncio.run, _send()).result(
                    timeout=30 + send_timeout - base_timeout), None
            finally:
                pool.shutdown(wait=False)
        except Exception as e:
            if _sched._interpreter_shutting_down(e):
                return _warned(shutdown_msg)
            # A result timeout leaves the pooled thread's send running: same in-flight ambiguity.
            if isinstance(e, TimeoutError):
                return _in_flight(30 + send_timeout - base_timeout)
            return _failed(e)
    except Exception as e:
        return _failed(e)


def _queue_for_live_reconnect(t: _TargetDelivery, content: str, media_files: list, delivery_errors: list) -> bool:
    """Hand a payload the live lane rejected retryably and the standalone lane then definitively
    failed (or provably could not attempt) to the delivery ledger, as a failed row owned by the
    adapter that rejected it: the post-reconnect sweep / retry timer redelivers it (#125363).
    Retryable = the reconnect-only ``send_path_degraded`` string, or a pre-send rejection
    (``_PRE_SEND_LIVE_REJECTIONS``) the adapter itself marked retryable (``SendResult.retryable``
    carried on ``DeliverySendError``) — e.g. Telegram's "Not connected" while the bot client
    rebuilds; the same wording with ``retryable=False`` is a permanent fatal. Only reached when the standalone
    lane proved nothing was sent (a sender dict's explicit ``retryable``, or a failure before the
    sender ran); a timeout, a lost answer or a partial send is NOT queued, so a replay cannot
    duplicate. The ledger carries text only; dropped attachments are reported.
    A standalone refusal that only the peer's next message lifts is queued too, for that message."""
    queued = False
    try:
        from gateway.delivery_ledger import (
            compute_obligation_id, is_peer_wait, is_reconnect_only, ledger_enabled, mark_failed, record_obligation)
        owed_error = t.standalone_error if is_peer_wait(t.standalone_error) else t.live_error
        retryable_live_rejection = is_reconnect_only(t.live_error) or is_peer_wait(owed_error) or (
            t.live_retryable is True and t.live_error in _PRE_SEND_LIVE_REJECTIONS)
        if not retryable_live_rejection or not ledger_enabled():
            return False
        session_key = f"cron:{t.platform_name}:{t.chat_id}" + (f":{t.thread_id}" if t.thread_id else "")
        # Only a transport sets the owner; without one a routed profile's own bot owes the text, never the
        # launch profile's (whose adapters carry no owner name).
        owner = getattr(getattr(t.transport, "adapter", None), "_owner_profile", None)
        if t.transport is None and get_hermes_home() != get_routing_process_hermes_home():
            owner = profiles.get_active_profile_name()
        # A quiet day can hold several runs with the same text: each is owed and settled by itself.
        run = f":{t.job.get('execution_id') or ''}" if is_peer_wait(owed_error) else ""
        obligation_id = compute_obligation_id(session_key, f"job:{t.job.get('id', '?')}{run}", content)
        record_obligation(
            obligation_id=obligation_id, session_key=session_key, platform=t.platform_name,
            chat_id=str(t.chat_id), thread_id=t.thread_id, content=content,
            routing_metadata={"profile": profiles.get_active_profile_name()},
            adapter_profile=owner)
        queued = True  # Startup can recover the pending row even if the retry stamp fails.
        mark_failed(obligation_id, str(owed_error))
        # Arm the in-process drain: this row lands in ``pending_retries`` (backoff tier 0, due in
        # ~30s), but the only arming sites for the flood worker are boot adoption and the
        # agent-reply finalizer — cron enters neither, so without this a retryable-marked row on
        # an adapter that never reconnects waits for the next boot's sweep (#127188 review).
        # Idempotent per (platform, profile): an already-parked worker is just woken to re-scan
        # deadlines in case this row is due sooner. Marshal onto the gateway loop — the cron
        # worker runs on its own thread without one.
        adapter = getattr(t.transport, "adapter", None)
        schedule = getattr(getattr(adapter, "gateway_runner", None), "_schedule_flood_redelivery", None)
        loop = getattr(t, "loop", None)
        if callable(schedule) and loop is not None:
            loop.call_soon_threadsafe(
                functools.partial(
                    schedule, t.platform_name,
                    profile=getattr(adapter, "_owner_profile", None)))
    except Exception:
        logger.warning("Job '%s': could not queue %s for post-reconnect redelivery",
                       t.job.get("id"), t.where, exc_info=True)
        return queued
    note = f"queued text for {t.where} for redelivery once " + (
        "the recipient writes to the bot again" if is_peer_wait(owed_error) else "the live adapter reconnects")
    if media_files:
        note += f" ({len(media_files)} attachment(s) not queued)"
    logger.warning("Job '%s': %s", t.job.get("id"), note)
    delivery_errors.append(note)
    if t.completes_run and not media_files:
        # Its arrival clears the run's delivery failure (cron.delivery_outcome.settle_redelivered).
        try:
            from cron.executions import book_owed_redelivery
            book_owed_redelivery(str(t.job.get("execution_id") or ""), obligation_id)
        except Exception:
            logger.warning("Job '%s': could not link the run to its queued text", t.job.get("id"), exc_info=True)
    return True


# Late-bound (see module docstring): the facade imports this module, so these load after it.
from cron import scheduler as _sched
from cron import scheduler_delivery as _delivery
from cron import scheduler_script as _script


def _hold_for_peer(t: _TargetDelivery, content: str, media_files: list, target_errors: list, delivery_errors: list) -> bool:
    """The live adapter refused the text until the recipient writes again: owe it now. The standalone sender
    talks to the same platform, and its own failure would only hide why the text has to wait."""
    from gateway.delivery_ledger import is_peer_wait
    if not is_peer_wait(t.live_error) or not _queue_for_live_reconnect(t, content, media_files, delivery_errors):
        return False
    delivery_errors.extend(target_errors)
    return True
