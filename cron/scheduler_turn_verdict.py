"""Turn-level failure evidence shared by cron execution and receipt recovery."""
import logging
from typing import Optional

CRON_FAILURE_MARKER = "[CRON_FAILURE]"


def _cron_failure_marker_error(text: str) -> Optional[str]:
    """Only the exact, standalone first line declares failure; keep the rest as evidence."""
    lines = (text or "").splitlines()
    if not lines or lines[0].rstrip() != CRON_FAILURE_MARKER:
        return None
    evidence = "\n".join(lines[1:]).strip()
    return evidence or "Cron agent reported failure."


def refused_turn_error(result: dict, final_response: str) -> Optional[str]:
    """Only positive refusals of every attempt declare a failed turn."""
    if _cron_failure_marker_error(final_response) is not None:
        return None
    attempted, refused = result.get("tool_calls_attempted"), result.get("tool_calls_refused")
    if attempted is None or attempted <= 0 or refused != attempted:
        return None
    logging.getLogger(__name__).info("Cron turn refused tools: %s", result.get("tool_calls_refused_names") or [])
    return ("Every tool call in this run was refused before it ran "
            "(by a plugin, guardrail, scope, terminal guard or approval policy); no work was done.")


def same_tool_failure_halt_error(result: dict, final_response: str = "") -> Optional[str]:
    """Return a [CRON_FAILURE]-prefixed error when a headless cron turn hits same_tool_failure_halt.

    Blocks raw interactive retry prompts ('I stopped retrying because I kept running ...') from
    being delivered to external targets as a completed cron response.
    """
    guardrail = result.get("guardrail") if isinstance(result.get("guardrail"), dict) else {}
    code = str(guardrail.get("code") or "").strip()
    exit_reason = str(result.get("turn_exit_reason") or "").strip()
    if code != "same_tool_failure_halt" and not (
        exit_reason == "guardrail_halt"
        and "I stopped retrying because I kept running " in (final_response or "")
    ):
        return None
    tool_name = str(guardrail.get("tool_name") or "unknown tool")
    count = guardrail.get("count")
    count_txt = f" ({count} failures)" if count else ""
    return (
        f"{CRON_FAILURE_MARKER}\n"
        f"Headless cron aborted on tool-loop halt (same_tool_failure_halt) for '{tool_name}'{count_txt}; "
        "interactive retry prompt suppressed from delivery."
    )
