"""Defensive cron workspace-context guard in agent/system_prompt.py (OpenSpec P3 task 1.2).

``_auto_load_parts`` and ``_context_files_part`` must return ``[]`` for ``platform == "cron"``
unless ``include_workspace_context`` is True, even when a caller builds an agent with
``skip_context_files=False`` directly. Non-cron platforms keep existing behaviour.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import system_prompt as sp

AUTO_LOAD_TEXT = "AUTO-LOADED SKILL BLOCK"
CONTEXT_TEXT = "WORKSPACE AGENTS.md CONTEXT"


def _agent(platform: str, **overrides):
    base = dict(
        platform=platform,
        skip_context_files=False,
        load_soul_identity=True,
        valid_tool_names={"skills_list", "skill_view"},
        session_id="s1",
        _memory_store=None,
        _memory_manager=None,
        _emit_status=lambda *_a, **_k: None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _auto_load(agent):
    with patch("agent.skill_commands.build_auto_load_prompt", return_value=(AUTO_LOAD_TEXT, ["x"], [])):
        return sp._auto_load_parts(agent)


def _context_files(agent):
    with patch("agent.prompt_builder.build_context_files_prompt", return_value=CONTEXT_TEXT):
        return sp._context_files_part(agent, None, True)


class TestCronGuard:
    def test_cron_without_opt_in_suppresses_auto_load(self):
        assert _auto_load(_agent("cron")) == []

    def test_cron_without_opt_in_suppresses_context_files(self):
        assert _context_files(_agent("cron")) == []

    def test_cron_explicit_false_suppresses_both(self):
        agent = _agent("cron", include_workspace_context=False)
        assert _auto_load(agent) == []
        assert _context_files(agent) == []

    def test_cron_opt_in_restores_both(self):
        agent = _agent("cron", include_workspace_context=True)
        assert _auto_load(agent) == [AUTO_LOAD_TEXT]
        assert _context_files(agent) == [CONTEXT_TEXT]

    def test_cron_skip_context_files_still_wins_over_opt_in(self):
        agent = _agent("cron", include_workspace_context=True, skip_context_files=True)
        assert _auto_load(agent) == []
        assert _context_files(agent) == []

    def test_helper_contract(self):
        assert sp._cron_suppresses_workspace_context(_agent("cron")) is True
        assert sp._cron_suppresses_workspace_context(_agent("cron", include_workspace_context=True)) is False
        assert sp._cron_suppresses_workspace_context(_agent("cli")) is False
        assert sp._cron_suppresses_workspace_context(SimpleNamespace()) is False


@pytest.mark.parametrize("platform", ["cli", "tui", "gateway", "desktop", "telegram", ""])
def test_non_cron_platforms_unchanged(platform):
    agent = _agent(platform)
    assert _auto_load(agent) == [AUTO_LOAD_TEXT]
    assert _context_files(agent) == [CONTEXT_TEXT]


def test_aiagent_accepts_include_workspace_context_with_init_parity():
    """AIAgent forwards every kwarg to init_agent, so both signatures must carry the flag."""
    from agent.agent_init import init_agent
    from run_agent import AIAgent

    ai_param = inspect.signature(AIAgent.__init__).parameters["include_workspace_context"]
    init_param = inspect.signature(init_agent).parameters["include_workspace_context"]
    assert ai_param.default is False
    assert init_param.default is False
