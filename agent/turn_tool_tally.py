"""Thread-safe positive refusal evidence bound to the attempt's original turn, and whether a tool of
that turn may have run when one of its tool rounds could not be saved."""
from functools import wraps
import json
import threading

_lock = threading.Lock()

MUTATING_APPROVAL_TOOLS = frozenset({"terminal", "write_file", "patch"})
_MAX_MUTATING_APPROVAL_REFUSALS = 5
_APPROVAL_DENY_SUBSTRINGS = (
    "approvals.tools",
    "approvals.deny",
    "user-defined deny rule",
    "cron_mode",
    "this cron session denies it",
    "cron jobs run without a user present to approve",
    "unattended_mode",
    "single_query_mode",
    "requires approval",
    "needs the user's approval",
    "approval required",
    "approval prompt",
    "waiting for approval",
    "was not approved",
    "user denied",
    "command denied:",
    "flagged as dangerous",
    "protected agent-instruction file",
)


def reset(agent):
    with _lock:
        agent._turn_tool_tally = {
            "issued": 0,
            "attempted": 0,
            "refused": 0,
            "refused_names": [],
            "not_started": 0,
            "unsaved_after_run": False,
            "mutating_approval_refusals": [],
        }


def _tally(agent):
    return getattr(agent, "_turn_tool_tally", None)


def _attempted_tally(agent):
    tally = _tally(agent)
    return tally if tally is not None and tally["attempted"] > 0 else None


def _may_have_run(tally) -> bool:
    # Calls with no proof they did not run (inline tools, connectors, malformed arguments) count as run.
    return tally["attempted"] > tally["refused"] + tally["not_started"]


def note_unsaved_round(agent) -> None:
    """A tool round could not be saved: record whether any call of this turn may have run (not refused,
    not stopped before its handler), so the storage explainer does not recommend a blind retry."""
    with _lock:
        tally = _tally(agent)
        if tally is not None:
            tally["unsaved_after_run"] = _may_have_run(tally)


def unsaved_after_run(agent) -> bool:
    with _lock:
        tally = _tally(agent)
        return tally is not None and tally["unsaved_after_run"]


def count_issued(agent, row) -> None:
    """Book the tool calls of one assistant row the turn staged into history (a model tool round, a
    scripted prelude step, a projected Codex row), counted when issued so later history rewrites
    (mid-turn user notes, compaction) cannot lose them."""
    calls = row.get("tool_calls") if isinstance(row, dict) else None
    if not isinstance(calls, list) or not calls:
        return
    with _lock:
        tally = _tally(agent)
        if tally is not None:
            tally["issued"] += len(calls)


def issued(agent) -> int:
    """Tool calls issued this turn (0 outside a turn)."""
    with _lock:
        tally = _tally(agent)
        return tally.get("issued", 0) if tally is not None else 0


def count_not_started(tally) -> None:
    """Book one registry call stopped before its handler on ``tally`` (a turn's tally; None outside a turn)."""
    if tally is not None:
        with _lock:
            tally["not_started"] += 1


def export(agent, result):
    with _lock:
        tally = _attempted_tally(agent)
        if isinstance(result, dict) and tally is not None:
            result.update(tool_calls_attempted=tally["attempted"], tool_calls_refused=tally["refused"],
                          tool_calls_refused_names=list(tally["refused_names"]))
            if tally.get("mutating_approval_refusals"):
                result["tool_calls_mutating_approval_refusals"] = [
                    {
                        "tool": str(entry["tool"]),
                        "reason_category": "approval_deny",
                        "unrecovered": bool(entry["unrecovered"]),
                    }
                    for entry in tally["mutating_approval_refusals"][:_MAX_MUTATING_APPROVAL_REFUSALS]
                ]
            # Preserve an explicit persistence-failure verdict (unsaved_after_run) when already stamped.
            result.setdefault("tools_may_have_run", _may_have_run(tally))


def _parse_json_dict(raw):
    if not isinstance(raw, str) or len(raw) >= 65536 or not raw.lstrip().startswith("{"):
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _guard_refused(name, result):
    if name != "terminal" or not isinstance(result, str) or len(result) >= 65536 or not result.lstrip().startswith("{"):
        return False
    try:
        body = json.loads(result)
    except ValueError:
        return False
    # exit_code -1: the approval / workdir envelope; 1: the terminal guards' ``_blocked_json``.
    return (isinstance(body, dict) and body.get("output") == "" and body.get("exit_code") in (-1, 1)
            and "error" in body and (body.get("status") in ("blocked", "pending_approval")
                                     or body.get("approval_pending") is True))


def count_attempt(agent):
    """Book one attempt that is not a refusal; returns the turn's tally (None outside a turn).
    A call whose arguments never parsed is answered before execution middleware runs, and it
    counts here: else one malformed call beside one refused call read as every call refused."""
    with _lock:
        tally = _tally(agent)
        if tally is not None:
            tally["attempted"] += 1
        return tally


def _is_mutating_approval_denial(name: str, state) -> bool:
    """True iff a mutating tool call was denied by approval policy (zero raw args/secrets stored)."""
    if name not in MUTATING_APPROVAL_TOOLS:
        return False
    if getattr(state, "block_error_type", None) == "tool_policy_block":
        return True
    raw_result = getattr(state, "result", None)
    body = _parse_json_dict(raw_result)
    if (
        name == "terminal"
        and body is not None
        and body.get("output") == ""
        and body.get("exit_code") == -1
        and "error" in body
        and (body.get("status") in ("blocked", "pending_approval") or body.get("approval_pending") is True)
    ):
        err_text = str(body.get("error") or "").lower()
        if "working directory" not in err_text:
            return True
    err_msg = ""
    if body is not None and isinstance(body.get("error"), str):
        err_msg = body["error"]
    elif getattr(state, "blocked", False) and isinstance(raw_result, str):
        err_msg = raw_result
    err_lower = err_msg.strip().lower()
    if not err_lower:
        return False
    if not (getattr(state, "blocked", False) or err_lower.startswith("blocked:")):
        return False
    return any(marker in err_lower for marker in _APPROVAL_DENY_SUBSTRINGS)


def _is_successful_mutating_call(name: str, state, *, refused: bool) -> bool:
    """True when a mutating tool call ran and succeeded without error or refusal."""
    if refused or name not in MUTATING_APPROVAL_TOOLS or getattr(state, "blocked", False):
        return False
    raw_result = getattr(state, "result", None)
    body = _parse_json_dict(raw_result)
    if name == "terminal":
        if body is not None:
            return body.get("exit_code") == 0 and not body.get("error")
        return isinstance(raw_result, str) and bool(raw_result.strip())
    if body is not None:
        return not body.get("error") and body.get("status") != "error"
    return raw_result is not None


def track_attempt(run):
    """Exceptions, unfinished calls and middleware short-circuits are attempts, never positive
    refusals: execution middleware may replace a call with a real result (cache, Relay handoff)."""
    @wraps(run)
    def tracked(agent, **kwargs):
        tally = count_attempt(agent)
        state = run(agent, **kwargs)
        if tally is not None:
            name = kwargs["function_name"]
            approval_denied = _is_mutating_approval_denial(name, state)
            refused = bool(state.blocked or _guard_refused(name, state.result) or approval_denied)
            with _lock:
                if refused:
                    tally["refused"] += 1
                    if name not in tally["refused_names"] and len(tally["refused_names"]) < 5:
                        tally["refused_names"].append(name)
                mutating_refusals = tally.get("mutating_approval_refusals")
                if isinstance(mutating_refusals, list):
                    if approval_denied:
                        if len(mutating_refusals) >= _MAX_MUTATING_APPROVAL_REFUSALS:
                            for idx, existing in enumerate(mutating_refusals):
                                if not existing.get("unrecovered", True):
                                    mutating_refusals.pop(idx)
                                    break
                        if len(mutating_refusals) < _MAX_MUTATING_APPROVAL_REFUSALS:
                            mutating_refusals.append(
                                {
                                    "tool": str(name),
                                    "reason_category": "approval_deny",
                                    "unrecovered": True,
                                }
                            )
                    elif mutating_refusals and _is_successful_mutating_call(name, state, refused=refused):
                        for existing in mutating_refusals:
                            existing["unrecovered"] = False
        return state
    return tracked
