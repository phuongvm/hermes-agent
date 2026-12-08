"""Code-skew retirement for Desktop-owned ``hermes serve --isolated`` backends reached over SSH.

Such a backend belongs to a Desktop on another machine: the host's updater never restarts it (only
the remote client holds its token and owner nonce), so after ``hermes update`` it keeps serving the
code it imported at startup against a tree that has moved on, and lazily imports new modules into
an old process. The idle watchdog (``web_server_idle_exit``) only fires once every client has left,
which a connected Desktop never does.

This watchdog polls ``gateway.code_skew`` (the boot revision the serve lifespan records, compared
with the checkout on disk) and, once no update is in flight and the retirement fence proves the
backend idle (and closes admission so no turn can start mid-teardown), exits cleanly. The client's
reconnect path respawns it from the new code. Every uncertain read (unknown revision, busy or
indeterminate ledgers, a live update) keeps the process up.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Optional

_log = logging.getLogger(__name__)

DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE = 75
DEFAULT_SKEW_POLL_S = 30.0
STANDALONE_SKEW_POLL_S = 15.0
# Two consecutive observations: a checkout mid-rewrite (ref file replaced, packed-refs repacked) can
# briefly read differently; a real update reads the new revision on every poll after it finishes.
_CONFIRMATIONS = 2
_HERMES_AGENT_REPO_SCOPE = "repo:oss/hermes-agent"

# ``(boot_rev, disk_rev)`` when the checkout drifted since boot, else None (``detect_code_skew``).
Skew = Optional[tuple[str, str]]


def is_supervised_dashboard_env() -> bool:
    """True when launched under the single-supervisor ``start-dashboard.cmd`` exit-75 loop."""
    return os.environ.get("HERMES_DASHBOARD_SUPERVISED") == "1"  # health: allow HX002 -- single-supervisor wrapper launch contract from start-dashboard.cmd


def apply_committed_retirement_shutdown(app_state: Any, *, desktop_owned: bool) -> None:
    """Record standalone exit-75 intent (when supervised) and signal Uvicorn graceful exit."""
    if (
        is_supervised_dashboard_env()
        and not desktop_owned
        and getattr(app_state, "ssh_isolated_clients", None) is None
    ):
        app_state.exit_code = DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE
    uvicorn_server = getattr(app_state, "uvicorn_server", None)
    if uvicorn_server is not None:
        uvicorn_server.should_exit = True


def should_retire_for_skew(*, skew: Skew, update_in_progress: bool) -> bool:
    """Retire only on a proven code change, and never while the tree may still be mid-swap."""
    return bool(skew) and not update_in_progress


def _update_in_progress() -> bool:
    try:
        from hermes_cli.update_lock import update_in_progress

        return update_in_progress()
    except Exception:  # health: allow BLE001 -- fail closed when update lock cannot be probed
        return True  # cannot prove the swap is over: wait


def _is_lease_record_active(rec: object, current_now: float) -> bool:
    from hermes_cli.workspace_lease_types import MAX_LEASE_TTL_S

    state = str(getattr(rec, "state", ""))
    mode = str(getattr(rec, "mode", ""))
    if mode != "exclusive_cutover" or state not in ("ACQUIRING", "ACQUIRED", "RELEASING"):
        return False
    expires_at = float(getattr(rec, "expires_at_epoch", 0.0) or 0.0)
    if expires_at > 0.0 and current_now > expires_at:
        return False
    max_expires = float(getattr(rec, "max_expires_at", 0.0) or 0.0)
    if max_expires > 0.0 and current_now > max_expires:
        return False
    acquired_at = float(getattr(rec, "acquired_at_epoch", 0.0) or 0.0)
    ttl_s = float(getattr(rec, "ttl_s", MAX_LEASE_TTL_S) or MAX_LEASE_TTL_S)
    if acquired_at > 0.0 and current_now > (acquired_at + min(ttl_s, MAX_LEASE_TTL_S)):
        return False
    return True


def _active_journal_blocks_repo_reload(journal_path: Path) -> bool:
    from hermes_cli.workspace_lease_types import CommitJournalRecord, scopes_overlap

    if not journal_path.exists():
        return False
    if not journal_path.is_file():
        return True
    raw_journal = json.loads(journal_path.read_text(encoding="utf-8"))
    if not isinstance(raw_journal, dict):
        return True
    active_raw = raw_journal.get("active_tx")
    if active_raw is None:
        return False
    if not isinstance(active_raw, dict):
        return True
    if not active_raw.get("tx_id"):
        return False
    tx = CommitJournalRecord.from_dict(active_raw)
    return tx.state in ("PUBLISH_INTENT", "PUBLISHED_LEDGER_PENDING") and scopes_overlap(
        tx.scope, _HERMES_AGENT_REPO_SCOPE
    )


def _repo_workspace_lease_active(
    lease_dir: Optional[Path] = None,
    *,
    now: Optional[float] = None,
) -> bool:
    """True when an exclusive ``repo:oss/hermes-agent`` workspace lease or commit tx is active.

    Absent ledger/journal fails safe (``False``); corrupt or unreadable state fails closed (``True``).
    """
    try:
        from hermes_cli.workspace_lease import _default_lease_dir
        from hermes_cli.workspace_lease_types import _LeaseLedger, scopes_overlap

        resolved_dir = Path(lease_dir) if lease_dir is not None else _default_lease_dir()
        current_now = time.time() if now is None else float(now)
        if _active_journal_blocks_repo_reload(resolved_dir / "workspace_lease.journal.json"):
            return True
        ledger_path = resolved_dir / "workspace_leases.json"
        if not ledger_path.exists():
            return False
        if not ledger_path.is_file():
            return True
        raw_ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        if not isinstance(raw_ledger, dict):
            return True
        ledger = _LeaseLedger.from_dict(raw_ledger, default_epoch=int(current_now))
        return any(
            scopes_overlap(active_scope, _HERMES_AGENT_REPO_SCOPE)
            and _is_lease_record_active(rec, current_now)
            for active_scope, rec in ledger.active_records.items()
        )
    except Exception:  # health: allow BLE001 -- fail closed when workspace lease ledger is unreadable
        return True


def _confirmed(fence, token, confirm: Optional[Callable[[], bool]]) -> bool:
    """Run ``confirm`` while the prepared fence holds admission frozen; reopen admission when it fails."""
    if confirm is None or confirm():
        return True
    fence.cancel(token)
    return False


def _run_retirement_watchdog(server, *, observe: Callable[[], Optional[str]], fence, poll_s: float,
                             max_polls: Optional[int], thread_name: str,
                             confirm: Optional[Callable[[], bool]] = None,
                             on_committed: Optional[Callable[[], None]] = None) -> threading.Thread:
    """Daemon thread shared by the retirement watchdogs: ``observe`` returns the log reason while
    retirement is warranted (else None); after ``_CONFIRMATIONS`` consecutive reasons the backend
    exits only through the retirement fence (proven idle, admission closed first). ``confirm``
    re-checks, with admission frozen, what the fence's idle proof does not see; False cancels."""
    if fence is None:
        from hermes_cli.backend_retirement import retirement

        fence = retirement

    def _loop() -> None:
        seen = polls = 0
        last_reason: Optional[str] = None
        while not getattr(server, "should_exit", False) and (max_polls is None or polls < max_polls):
            polls += 1
            reason = observe()
            if reason and reason == last_reason:
                seen += 1
            elif reason:
                last_reason = reason
                seen = 1
            else:
                last_reason = None
                seen = 0
            if seen >= _CONFIRMATIONS:
                permit = fence.prepare()
                if (permit.get("ok") and _confirmed(fence, permit.get("token"), confirm)
                        and fence.commit(permit.get("token")).get("ok")):
                    if on_committed is not None:
                        on_committed()
                    _log.warning("%s", reason)
                    server.should_exit = True
                    return
            time.sleep(poll_s)

    thread = threading.Thread(target=_loop, daemon=True, name=thread_name)
    thread.start()
    return thread


def start_code_skew_watchdog(server, *, skew_fn: Optional[Callable[[], Skew]] = None,
                             update_probe: Callable[[], bool] = _update_in_progress,
                             lease_probe: Callable[[], bool] = _repo_workspace_lease_active,
                             supervised_probe: Callable[[], bool] = is_supervised_dashboard_env,
                             fence=None, poll_s: Optional[float] = None,
                             max_polls: Optional[int] = None,
                             standalone: bool = False,
                             on_committed: Optional[Callable[[], None]] = None) -> threading.Thread:
    """Daemon thread that sets ``server.should_exit`` once the loaded code is provably stale and
    the backend is provably idle. ``max_polls`` bounds the loop for tests only."""
    if skew_fn is None:
        from gateway.code_skew import detect_code_skew

        skew_fn = detect_code_skew
    read_skew: Callable[[], Skew] = skew_fn
    effective_poll_s = (
        (STANDALONE_SKEW_POLL_S if standalone else DEFAULT_SKEW_POLL_S)
        if poll_s is None
        else poll_s
    )

    def _observe() -> Optional[str]:
        if standalone and not supervised_probe():
            return None
        skew = read_skew()
        if not (skew and should_retire_for_skew(skew=skew, update_in_progress=update_probe())):
            return None
        if standalone and lease_probe():
            return None
        if standalone:
            return (
                "Standalone supervised dashboard loaded {} but the checkout on disk is now {}; "
                "retiring with exit code {} for supervisor respawn.".format(
                    *skew, DASHBOARD_CODE_SKEW_RELOAD_EXIT_CODE
                )
            )
        return ("SSH-isolated backend loaded {} but the install is now at {}; "
                "retiring so its client respawns it on the new code.".format(*skew))

    confirm = (
        (lambda: supervised_probe() and (not update_probe()) and (not lease_probe()))
        if standalone
        else None
    )
    thread_name = (
        "standalone-dashboard-skew-watchdog" if standalone else "ssh-isolated-skew-watchdog"
    )
    return _run_retirement_watchdog(
        server,
        observe=_observe,
        fence=fence,
        poll_s=effective_poll_s,
        max_polls=max_polls,
        thread_name=thread_name,
        confirm=confirm,
        on_committed=on_committed,
    )
