"""The old module name of the tool list and the call path, kept for releases and plugins until v0.27.0.

The code is ``tools/schemas.py`` (loading the tools and the tool list sent to the model) and
``tools/calls.py`` (one model tool call). Importing this module still loads the built-in and plugin
tools, through ``tools.schemas``. Nothing in this repository imports it: a process that started on a
release up to v0.23.5 imports some of these names inside functions after an update, and pinned catalog
plugins import the public ones.
"""

from tools.arg_coercion import coerce_tool_args
from tools.calls import (
    _AGENT_LOOP_TOOLS, _LEGACY_TOOL_ALIASES, _apply_transform_tool_result_hook, _approval_observability,
    _emit_post_tool_call_hook, handle_function_call, suppress_post_tool_call_hook)
from tools.context import CallIds as _CallIds, run_async as _run_async
from tools.results import _sanitize_tool_error
from tools.schemas import (
    TOOLSET_REQUIREMENTS, _DYNAMIC_SCHEMA_REWRITERS, _clear_tool_defs_cache, check_tool_availability,
    check_toolset_requirements, get_all_tool_names, get_available_toolsets, get_tool_definitions,
    get_toolset_for_tool)
from tools.toolsets import _LEGACY_TOOLSET_MAP, _apply_toolset_selection, _select_tool_names


def get_openspec_enforcement_status() -> bool:
    """Helper to check if OpenSpec enforcement is active."""
    import sqlite3
    import hermes_state
    try:
        db = hermes_state.SessionDB()
        with sqlite3.connect(db._db_path) as conn:
            c = conn.cursor()
            c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='openspec_registry'")
            if not c.fetchone():
                return False
            # If table exists, check if any rows exist. For simple active checking.
            c.execute("SELECT 1 FROM openspec_registry LIMIT 1")
            return bool(c.fetchone())
    except Exception:
        return False
