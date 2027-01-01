"""Turn-level failure evidence shared by cron execution and receipt recovery."""
import logging
import re
from typing import Optional

CRON_FAILURE_MARKER = "[CRON_FAILURE]"
_MUTATING_APPROVAL_TOOLS = frozenset({"terminal", "write_file", "patch"})
# A report that stopped right after opening bold, a heading or a code block ("🔍 **"): no letter or digit of
# any script, then one Markdown opener with nothing behind it. "✅", "42", "#" and "***" are answers.
_UNFINISHED_MARKUP = re.compile(r"[^\w*#`]*(?:\*\*|#{2,6}|```)")


def _cron_failure_marker_error(text: str) -> Optional[str]:
    """Only the exact, standalone first line declares failure; keep the rest as evidence."""
    lines = (text or "").splitlines()
    if not lines or lines[0].rstrip() != CRON_FAILURE_MARKER:
        return None
    evidence = "\n".join(lines[1:]).strip()
    return evidence or "Cron agent reported failure."


def useless_turn_error(result: dict, final_response: str) -> Optional[str]:
    """A turn that did no work (every tool call refused) or whose whole answer is an unfinished Markdown opener."""
    if _UNFINISHED_MARKUP.fullmatch(final_response.strip()):
        return f"The model stopped before writing its report. Its whole answer was: {final_response.strip()}"
    return refused_turn_error(result, final_response)


def refused_turn_error(result: dict, final_response: str) -> Optional[str]:
    """Fail turns where every attempt was refused OR an unrecovered mutating approval denial occurred."""
    if _cron_failure_marker_error(final_response) is not None:
        return None
    attempted, refused = result.get("tool_calls_attempted"), result.get("tool_calls_refused")
    if attempted is not None and attempted > 0 and refused == attempted:
        logging.getLogger(__name__).info("Cron turn refused tools: %s", result.get("tool_calls_refused_names") or [])
        return ("Every tool call in this run was refused before it ran "
                "(by a plugin, guardrail, scope, terminal guard or approval policy); no work was done.")

    mutating_refusals = result.get("tool_calls_mutating_approval_refusals")
    if isinstance(mutating_refusals, list):
        unrecovered_tools: list[str] = []
        for entry in mutating_refusals:
            if (
                isinstance(entry, dict)
                and entry.get("reason_category") == "approval_deny"
                and entry.get("unrecovered") is True
            ):
                tool_name = str(entry.get("tool") or "").strip()
                if tool_name in _MUTATING_APPROVAL_TOOLS and tool_name not in unrecovered_tools:
                    unrecovered_tools.append(tool_name)
        if unrecovered_tools:
            logging.getLogger(__name__).info(
                "Cron turn had unrecovered mutating approval refusal(s): %s", unrecovered_tools
            )
            return (
                f"Cron turn had unrecovered approval-policy refusal(s) on mutating tool(s) "
                f"({', '.join(unrecovered_tools)}); refusing false-green completion."
            )
    return None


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
