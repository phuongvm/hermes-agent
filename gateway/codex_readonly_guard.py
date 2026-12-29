"""Provenance-aware mechanical read-only tool guard for receiving `sender_surface == 'codex'` turns.

Shared across all three tool execution boundaries:
1. `agent/tool_executor.py` (pre-hook, post-`coerce_tool_args`, and final `dispatch`)
2. `tools/calls.py::_pre_dispatch_guards` (early direct-registry check independent of `skip_pre_tool_call_hook`)
3. `tools/calls.py::_execute_tool -> _dispatch` (innermost post-`tool_execution` middleware check independent of `tool_policy_checked`)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
from pathlib import Path
import shlex
from typing import Any

_CODEX_TOOL_ALIASES: dict[str, str] = {
    "todo": "todo_list",
    "cronjob": "cronjob_manage",
    "process": "process_manage",
}
_CODEX_ALLOWED_PURE_READ_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "search_files",
        "tool_search",
        "tool_describe",
        "session_search",
    }
)
_CODEX_READONLY_PROCESS_ACTIONS: frozenset[str] = frozenset({"list", "poll", "log", "wait"})
_CODEX_READONLY_BINARIES: frozenset[str] = frozenset(
    {
        "ls",
        "dir",
        "pwd",
        "cat",
        "head",
        "tail",
        "wc",
        "stat",
        "file",
        "which",
        "where",
        "whoami",
        "uname",
        "hostname",
        "date",
        "rg",
        "ripgrep",
        "grep",
        "egrep",
        "fgrep",
        "tree",
        "echo",
        "printf",
        "true",
        "test",
    }
)
_CODEX_READONLY_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "rev-parse",
        "branch",
        "tag",
        "ls-files",
        "grep",
        "blame",
        "shortlog",
        "describe",
        "cat-file",
        "rev-list",
        "for-each-ref",
        "remote",
    }
)
_CODEX_GIT_FLAGS_WITH_ARG: frozenset[str] = frozenset({"-C", "--git-dir", "--work-tree"})
_CODEX_GIT_SAFE_BOOL_FLAGS: frozenset[str] = frozenset({"--no-pager", "--bare", "--no-optional-locks"})
_CODEX_GIT_FORBIDDEN_SUBARGS: frozenset[str] = frozenset({"--output", "--ext-diff", "--textconv"})
_CODEX_GIT_BRANCH_FLAGS: frozenset[str] = frozenset(
    {
        "-a",
        "--all",
        "-r",
        "--remotes",
        "-v",
        "-vv",
        "--verbose",
        "--show-current",
        "--no-color",
        "--abbrev",
        "--no-abbrev",
        "--column",
        "--no-column",
        "-l",
        "--list",
    }
)
_CODEX_GIT_TAG_LIST_FLAGS: frozenset[str] = frozenset(
    {"-l", "--list", "-n", "--no-color", "--column", "--no-column"}
)
_CODEX_GIT_LIST_EQ_PREFIXES: tuple[str, ...] = (
    "--format=",
    "--sort=",
    "--color=",
    "--abbrev=",
    "--points-at=",
    "--contains=",
    "--no-contains=",
    "--merged=",
    "--no-merged=",
)
_CODEX_FORBIDDEN_PS_TOKENS: frozenset[str] = frozenset(
    {
        "out-file",
        "set-content",
        "add-content",
        "remove-item",
        "move-item",
        "copy-item",
        "new-item",
        "invoke-expression",
        "iex",
        "start-process",
        "tee",
    }
)
_CODEX_PYTHON_BINARIES: frozenset[str] = frozenset(
    {"python", "python3", "python.exe", "python3.exe"}
)
_CODEX_PYTHON_SAFE_FLAGS: frozenset[str] = frozenset({"-B", "-E", "-u", "-S", "-I"})
_CODEX_GLOBAL_OPTS_WITH_ARG: frozenset[str] = frozenset(
    {"--node", "--base-url", "--inventory-file", "--hermes-home"}
)
_CODEX_FORBIDDEN_FIND_FLAGS: frozenset[str] = frozenset(
    {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
)


def _token_basename(token: str) -> str:
    cleaned = token.strip().replace("\\", "/")
    return Path(cleaned).name.lower() if cleaned else ""


def _is_unquoted_meta(ch: str, next_ch: str, *, in_double: bool) -> bool:
    if ch == "`" or (ch == "$" and next_ch in ("(", "{")):
        return True
    return (not in_double) and ch in (";", "|", "&", ">", "<")


def _has_unquoted_shell_chaining_or_expansion(cmd: str) -> bool:
    """Detect shell chaining, pipes, redirection, newlines, backticks, or command substitution."""
    if any(ch in cmd for ch in ("\n", "\r", "\x00")):
        return True
    in_single = False
    in_double = False
    escaped = False
    n = len(cmd)
    for i, ch in enumerate(cmd):
        if escaped:
            escaped = False
            continue
        if in_single:
            in_single = ch != "'"
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        next_ch = cmd[i + 1] if (i + 1) < n else ""
        if _is_unquoted_meta(ch, next_ch, in_double=in_double):
            return True
        if ch == '"' and in_double:
            in_double = False
        elif not in_double and ch in ("'", '"'):
            in_single = ch == "'"
            in_double = ch == '"'
    return in_single or in_double


def _check_codex_python_prefix(prefix: list[str]) -> str | None:
    if not prefix:
        return None
    if _token_basename(prefix[0]) not in _CODEX_PYTHON_BINARIES:
        return (
            "Codex peer consultation turn denied codex_control.py wrapper; "
            "only direct python or codex_control.py invocation is allowed."
        )
    for p_tok in prefix[1:]:
        if p_tok not in _CODEX_PYTHON_SAFE_FLAGS:
            return f"Codex peer consultation turn denied python flag {p_tok!r} before codex_control.py."
    return None


def _scan_codex_global_opts(rest: list[str]) -> tuple[str | None, list[str], str | None]:
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        if tok == "--json" or any(tok.startswith(f"{g}=") for g in _CODEX_GLOBAL_OPTS_WITH_ARG):
            idx += 1
            continue
        if tok in _CODEX_GLOBAL_OPTS_WITH_ARG:
            if idx + 1 >= len(rest):
                return None, [], f"Codex peer consultation turn missing value for {tok}."
            idx += 2
            continue
        if tok.startswith("-"):
            return None, [], f"Codex peer consultation turn denied unknown global option {tok!r} on codex_control.py."
        return tok, rest[idx + 1 :], None
    return None, [], None


def _extract_opt_value(tail: list[str], flag: str) -> tuple[bool, str | None, str | None]:
    """Extract `--flag val` or `--flag=val` returning `(found, value, error)`."""
    found = False
    value: str | None = None
    i = 0
    prefix = f"{flag}="
    while i < len(tail):
        tok = tail[i]
        if tok == flag:
            if i + 1 >= len(tail):
                return True, None, f"Codex peer consultation turn missing value for {flag}."
            found = True
            value = tail[i + 1].strip()
            i += 2
            continue
        if tok.startswith(prefix):
            found = True
            value = tok.split("=", 1)[1].strip()
        i += 1
    return found, value, None


def _validate_codex_reply_handoff_tokens(tokens: list[str], script_idx: int) -> str | None:
    """Allow strictly a single unchained `codex_control.py ... handoff ... --intent REPLY` invocation."""
    if prefix_err := _check_codex_python_prefix(tokens[:script_idx]):
        return prefix_err
    rest = tokens[script_idx + 1 :]
    if not rest:
        return "Codex peer consultation turn requires `codex_control.py ... handoff --intent REPLY`."
    subcommand, tail, scan_err = _scan_codex_global_opts(rest)
    if scan_err is not None:
        return scan_err
    if subcommand != "handoff":
        return (
            f"Codex peer consultation turn denied `codex_control.py {subcommand or ''}`; "
            "only `codex_control.py ... handoff --intent REPLY` is permitted."
        )
    _has_intent, intent_val, intent_err = _extract_opt_value(tail, "--intent")
    if intent_err is not None:
        return intent_err
    if intent_val != "REPLY":
        return (
            "Codex peer consultation turn permits `codex_control.py ... handoff` strictly with "
            f"`--intent REPLY` (got {intent_val!r})."
        )
    has_safety, safety_val, safety_err = _extract_opt_value(tail, "--safety-mode")
    if safety_err is not None:
        return safety_err
    if has_safety and safety_val != "read_only_default":
        return f"Codex peer consultation turn denied non-read-only safety_mode {safety_val!r} on codex_control.py handoff."
    return None


def _check_git_branch_args(sub_args: list[str]) -> str | None:
    has_list = "-l" in sub_args or "--list" in sub_args
    for sa in sub_args:
        if sa.startswith("-"):
            if sa not in _CODEX_GIT_BRANCH_FLAGS and not sa.startswith(_CODEX_GIT_LIST_EQ_PREFIXES):
                return f"Codex peer consultation turn denied mutating or unsupported git branch flag {sa!r}."
        elif not has_list:
            return "Codex peer consultation turn denied positional git branch creation; use --list/-l or --show-current."
    return None


def _check_git_tag_args(sub_args: list[str]) -> str | None:
    if not sub_args:
        return None
    if "-l" not in sub_args and "--list" not in sub_args:
        return "Codex peer consultation turn denied git tag mutation; only bare `git tag` or `git tag -l/--list` is allowed."
    for sa in sub_args:
        if sa.startswith("-") and sa not in _CODEX_GIT_TAG_LIST_FLAGS and not sa.startswith(_CODEX_GIT_LIST_EQ_PREFIXES):
            return f"Codex peer consultation turn denied mutating or unsupported git tag flag {sa!r}."
    return None


def _check_git_remote_args(sub_args: list[str]) -> str | None:
    if not sub_args or sub_args in (["-v"], ["--verbose"]):
        return None
    action, rest = sub_args[0], sub_args[1:]
    if action == "get-url":
        pos = [a for a in rest if not a.startswith("-")]
        bad_flags = [a for a in rest if a.startswith("-") and a not in ("--push", "--all")]
        if len(pos) == 1 and not bad_flags:
            return None
        return "Codex peer consultation turn requires `git remote get-url [--push] [--all] <name>`."
    if action == "show":
        pos = [a for a in rest if not a.startswith("-")]
        bad_flags = [a for a in rest if a.startswith("-") and a != "-n"]
        if len(pos) <= 1 and not bad_flags:
            return None
        return "Codex peer consultation turn requires `git remote show [-n] [name]`."
    return f"Codex peer consultation turn denied mutating git remote subcommand {action!r}."


_GIT_SUBCMD_VALIDATORS: dict[str, Callable[[list[str]], str | None]] = {
    "branch": _check_git_branch_args,
    "tag": _check_git_tag_args,
    "remote": _check_git_remote_args,
}


def _scan_git_subcommand(git_args: list[str]) -> tuple[str | None, list[str], str | None]:
    eq_prefixes = ("--git-dir=", "--work-tree=")
    idx = 0
    while idx < len(git_args):
        tok = git_args[idx]
        if tok in _CODEX_GIT_SAFE_BOOL_FLAGS or tok.startswith(eq_prefixes):
            idx += 1
            continue
        if tok in _CODEX_GIT_FLAGS_WITH_ARG:
            if idx + 1 >= len(git_args):
                return None, [], f"Codex peer consultation turn malformed git flag {tok}."
            idx += 2
            continue
        if tok.startswith("-"):
            return None, [], f"Codex peer consultation turn denied git global option {tok!r}."
        return tok, git_args[idx + 1 :], None
    return None, [], None


def _validate_codex_readonly_git_tokens(git_args: list[str]) -> str | None:
    subcmd, sub_args, scan_err = _scan_git_subcommand(git_args)
    if scan_err is not None:
        return scan_err
    if subcmd not in _CODEX_READONLY_GIT_SUBCOMMANDS:
        return (
            f"Codex peer consultation turn denied mutating or unsupported git subcommand {subcmd!r}; "
            "only read-only git inspection is permitted."
        )
    if any(sa in _CODEX_GIT_FORBIDDEN_SUBARGS or sa.startswith("--output=") for sa in sub_args):
        return "Codex peer consultation turn denied git file-write or external-diff option."
    validator = _GIT_SUBCMD_VALIDATORS.get(subcmd)
    return validator(sub_args) if validator is not None else None


def _validate_find_tokens(find_args: list[str]) -> str | None:
    if any(tok.lower() in _CODEX_FORBIDDEN_FIND_FLAGS for tok in find_args):
        return "Codex peer consultation turn denied mutating find flags."
    return None


_TERMINAL_HEAD_VALIDATORS: dict[str, Callable[[list[str]], str | None]] = {
    "git": _validate_codex_readonly_git_tokens,
    "git.exe": _validate_codex_readonly_git_tokens,
    "find": _validate_find_tokens,
    "find.exe": _validate_find_tokens,
}


def _check_bridge_script_tokens(tokens: list[str]) -> tuple[bool, str | None]:
    lower_bases = [_token_basename(t) for t in tokens]
    if any(t.lower() in _CODEX_FORBIDDEN_PS_TOKENS for t in tokens):
        return True, "Codex peer consultation turn denied mutating shell cmdlet/operator in terminal command."
    if "notify_antigravity.py" in lower_bases:
        return True, "Codex peer consultation turn denied notify_antigravity.py execution."
    if "hermes_control.py" in lower_bases:
        return (
            True,
            "Codex peer consultation turn denied hermes_control.py execution; "
            "return replies strictly via `codex_control.py ... handoff --intent REPLY`.",
        )
    if "codex_control.py" in lower_bases:
        if lower_bases.count("codex_control.py") > 1:
            return True, "Codex peer consultation turn denied multiple codex_control.py invocations."
        return True, _validate_codex_reply_handoff_tokens(tokens, lower_bases.index("codex_control.py"))
    return False, None


def _validate_codex_readonly_terminal(tool_args: Mapping[str, Any] | None) -> str | None:
    if not isinstance(tool_args, Mapping):
        return "Codex peer consultation turn denied terminal call with non-object arguments."
    if bool(tool_args.get("background")):
        return "Codex peer consultation turn denied background terminal execution."
    raw_cmd = tool_args.get("command")
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        return "Codex peer consultation turn denied empty terminal command."
    cmd = raw_cmd.strip()
    if _has_unquoted_shell_chaining_or_expansion(cmd):
        return (
            "Codex peer consultation turn denied shell chaining, piping, redirection, or command "
            "substitution in terminal command."
        )
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        return "Codex peer consultation turn denied terminal command with unbalanced quotes."
    if not tokens:
        return "Codex peer consultation turn denied empty terminal command."

    handled, script_err = _check_bridge_script_tokens(tokens)
    if handled:
        return script_err

    eff_tokens = tokens[1:] if _token_basename(tokens[0]) in ("rtk", "rtk.exe") else tokens
    if not eff_tokens:
        return "Codex peer consultation turn denied bare rtk invocation."

    head = _token_basename(eff_tokens[0])
    head_validator = _TERMINAL_HEAD_VALIDATORS.get(head)
    if head_validator is not None:
        return head_validator(eff_tokens[1:])
    if head in _CODEX_READONLY_BINARIES:
        return None
    return (
        f"Codex peer consultation turn is strictly read-only and denied terminal command {eff_tokens[0]!r}; "
        "only unchained read-only inspection commands or a single `codex_control.py ... handoff --intent REPLY` are allowed."
    )


def _validate_codex_todo_readonly(tool_args: Mapping[str, Any] | None) -> str | None:
    if tool_args is None:
        return None
    if not isinstance(tool_args, Mapping):
        return "Codex peer consultation turn denied todo_list/todo with non-object arguments."
    if tool_args.get("todos") is not None:
        return (
            "Codex peer consultation turn denied mutating todo_list/todo call "
            "(todos must not be supplied); only read-only task inspection is allowed."
        )
    return None


def _validate_codex_process_readonly(tool_args: Mapping[str, Any] | None) -> str | None:
    if not isinstance(tool_args, Mapping):
        return "Codex peer consultation turn denied process_manage with non-object arguments."
    action = str(tool_args.get("action") or "").strip().lower()
    if action not in _CODEX_READONLY_PROCESS_ACTIONS:
        return (
            f"Codex peer consultation turn denied process_manage action={action!r}; "
            "only read-only process inspection (list, poll, log, wait) is allowed."
        )
    return None


def _parse_nested_tool_entry_args(e_name: str, raw_args: Any) -> tuple[Mapping[str, Any] | None, str | None]:
    if raw_args is None:
        return {}, None
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args, strict=False) if raw_args.strip() else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            return None, f"Codex peer consultation turn denied invalid JSON arguments for {e_name!r}."
        raw_args = parsed
    if not isinstance(raw_args, Mapping):
        return None, f"Codex peer consultation turn denied non-object arguments for {e_name!r}."
    return raw_args, None


def _validate_codex_tool_call_batch(tool_args: Mapping[str, Any] | None) -> str | None:
    if not isinstance(tool_args, Mapping):
        return "Codex peer consultation turn denied malformed tool_call arguments."
    raw_calls = tool_args.get("calls")
    if raw_calls is None and isinstance(tool_args.get("name"), str):
        raw_calls = [{"name": tool_args.get("name"), "arguments": tool_args.get("arguments") or {}}]
    elif isinstance(raw_calls, str):
        try:
            raw_calls = json.loads(raw_calls, strict=False)
        except (json.JSONDecodeError, TypeError, ValueError):
            return "Codex peer consultation turn denied invalid JSON in tool_call.calls."
    if not isinstance(raw_calls, list) or not raw_calls:
        return "Codex peer consultation turn denied empty or invalid tool_call.calls."
    for entry in raw_calls:
        if not isinstance(entry, Mapping):
            return "Codex peer consultation turn denied malformed tool_call entry."
        e_name = str(entry.get("name") or "").strip()
        e_args, parse_err = _parse_nested_tool_entry_args(e_name, entry.get("arguments"))
        if parse_err is not None:
            return parse_err
        if inner_refusal := codex_peer_readonly_tool_refusal(e_name, e_args):
            return inner_refusal
    return None


_CODEX_SPECIAL_TOOL_VALIDATORS: dict[str, Callable[[Mapping[str, Any] | None], str | None]] = {
    "tool_call": _validate_codex_tool_call_batch,
    "terminal": _validate_codex_readonly_terminal,
    "process_manage": _validate_codex_process_readonly,
    "todo_list": _validate_codex_todo_readonly,
}


def codex_peer_readonly_tool_refusal(
    tool_name: str,
    tool_args: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a refusal string when the active turn's `handoff_provenance_v1.sender_surface == 'codex'` and `(tool_name, tool_args)` is not strictly read-only."""
    from gateway import session_operator

    prov = session_operator.admission_handoff_provenance()
    if not isinstance(prov, Mapping) or str(prov.get("sender_surface") or "").strip() != "codex":
        return None

    raw_name = str(tool_name or "").strip()
    if not raw_name:
        return "Codex peer consultation turn denied empty tool name."
    norm_name = _CODEX_TOOL_ALIASES.get(raw_name, raw_name)

    validator = _CODEX_SPECIAL_TOOL_VALIDATORS.get(norm_name)
    if validator is not None:
        return validator(tool_args)
    if norm_name in _CODEX_ALLOWED_PURE_READ_TOOLS:
        return None
    return (
        f"Codex peer consultation turn (sender_surface='codex') is strictly read-only and refuses tool "
        f"'{raw_name}'. Allowed tools: read_file, search_files, read-only todo_list, read-only process_manage, "
        "and unchained read-only terminal inspection or a single `codex_control.py ... handoff --intent REPLY`."
    )
