"""A delegated child's native task intent survives committed in-place compaction."""

from contextlib import closing
from pathlib import Path

from agent.delegation_context import current_task_intent, native_task_intent
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.fake_llm_provider import FakeLLMServer, write_hermes_home
from tests.fixtures.context_engine_doubles import HookEngine
from tests.fixtures.storage_seed import seed_session


class _ShrinkingEngine(HookEngine):
    def compress(self, messages, current_tokens=None, focus_topic=None, force=False, memory_context=""):
        self.compression_count += 1
        return [{"role": "user", "content": "[CONTEXT COMPACTION] summary"}, dict(messages[-1])]


def test_delegated_intent_survives_compression_boundary(tmp_path: Path, monkeypatch):
    sid, parent = "original-session", "delegating-parent"
    home = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    with FakeLLMServer() as llm, closing(open_persistence(profile_scope(home=tmp_path))) as db:
        write_hermes_home(home, llm.base_url)
        from run_agent import AIAgent

        seed_session(db, parent, "cli")
        seed_session(db, sid, "cli")
        agent = AIAgent(
            base_url=llm.base_url, api_key="sk-fake-e2e", provider="custom", model="fake-model",
            quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=["todo"],
            session_id=sid, persistence=db,
        )
        agent._parent_session_id = parent
        boundaries = []

        def on_start(session_id, **kwargs):
            if kwargs.get("boundary_reason") == "compression":
                boundaries.append((session_id, kwargs["old_session_id"]))

        agent.context_compressor = _ShrinkingEngine(on_start)
        messages = [
            {"role": "user", "content": "Draft a proposal. " * 100},
            {"role": "assistant", "content": "Here is the draft."},
            {"role": "user", "content": "Save it."},
            {"role": "assistant", "content": "Saved."},
        ]
        with native_task_intent(
            actor_session_id=sid, parent_session_id=parent, goal="Write proposal.md.", context=None,
        ) as intent:
            assert intent is not None
            agent._compress_context(messages, "sys", approx_tokens=10_000)
            assert agent._last_compaction_in_place is True
            assert agent.session_id == sid
            assert boundaries == [(sid, sid)]
            assert current_task_intent(agent.session_id, parent) is intent
        assert current_task_intent(sid, parent) is None
