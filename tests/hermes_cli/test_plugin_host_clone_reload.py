"""Regression tests for plugin hot-reload preserving per-agent cloned objects and turn_usage degradation."""

from __future__ import annotations

import io
import logging
from types import SimpleNamespace

import pytest

from agent.context_engine import ContextEngine
from hermes_cli.plugin_host_child import HostRuntime
from hermes_cli.plugin_host_wire import PluginHostUnavailable


class _DummyEngine(ContextEngine):
    """Minimal ContextEngine whose clone_for_agent returns a per-agent clone."""

    def __init__(self, tag: str = "root") -> None:
        self.tag = tag
        self.seen_tokens: list[int] = []
        self.threshold_tokens = 80_000
        self.context_length = 100_000

    @property
    def name(self) -> str:
        return "dummy_engine"

    def update_from_response(self, usage: dict) -> None:
        self.seen_tokens.append(int(usage.get("prompt_tokens", 0)))

    def should_compress(self, prompt_tokens: int = 0) -> bool:
        return False

    def should_compress_preflight(self, messages: list) -> bool:
        return False

    def compress(self, messages: list, current_tokens: int = 0):  # type: ignore[override]
        return messages

    def clone_for_agent(self) -> _DummyEngine:
        return _DummyEngine(tag=f"{self.tag}:clone")


def _make_runtime() -> HostRuntime:
    return HostRuntime(io.BytesIO(), io.BytesIO())


def test_op_unload_preserves_proxy_owned_cloned_objects_until_op_release() -> None:
    """Unloading a plugin drops singleton/callable registrations without evicting active per-agent clones."""
    rt = _make_runtime()
    try:
        plugin_key = "register_context_engine:dummy"
        rt.loads[plugin_key] = 1
        owner = (plugin_key, 1)
        root_engine = _DummyEngine("root")
        root_desc = rt._describe_object(owner, root_engine)
        root_ref = int(root_desc["__object__"])

        tool_desc = rt.ref_for(owner, lambda: "ok", allow_objects=False)
        assert tool_desc is not None
        tool_ref = int(tool_desc["__callable__"])

        # Simulate agent_init calling clone_for_agent() across obj_invoke.
        clone_wire = rt.op_obj_invoke({"ref": root_ref, "method": "clone_for_agent", "args": [], "kwargs": {}})
        clone_ref = int(clone_wire["__object__"])
        assert clone_ref != root_ref

        # Hot-reload unloads the plugin while the per-agent clone is still held by a running cron turn.
        rt.op_release({"refs": [(root_ref, False)]})
        unload_res = rt.op_unload({"plugin_key": plugin_key})
        assert unload_res == {"errors": [], "held": True}

        # Plugin-level singleton and tool callable MUST be released by op_unload.
        with pytest.raises(LookupError, match="was released"):
            rt.op_obj_invoke({"ref": root_ref, "method": "update_from_response", "args": [[{"prompt_tokens": 1}]], "kwargs": {}})
        with pytest.raises(LookupError, match="was released"):
            rt.op_invoke({"ref": tool_ref, "args": [], "kwargs": {}})

        # Active per-agent clone MUST survive op_unload so in-flight turns can finish accounting.
        rt.op_obj_invoke(
            {"ref": clone_ref, "method": "update_from_response", "args": [{"prompt_tokens": 512}], "kwargs": {}}
        )
        seen = rt.op_obj_getattr({"ref": clone_ref, "name": "seen_tokens"})
        assert seen == [512]

        # Nested subagent clone from an already-unloaded parent clone also stays proxy-owned.
        sub_wire = rt.op_obj_invoke({"ref": clone_ref, "method": "clone_for_agent", "args": [], "kwargs": {}})
        sub_ref = int(sub_wire["__object__"])

        # Once weakref.finalize fires op_release, both clones are freed cleanly.
        assert rt.op_release({"refs": [(clone_ref, True), (sub_ref, True)]}) == [owner]
        with pytest.raises(LookupError, match="was released"):
            rt.op_obj_invoke(
                {"ref": clone_ref, "method": "update_from_response", "args": [{"prompt_tokens": 1}], "kwargs": {}}
            )
        with pytest.raises(LookupError, match="was released"):
            rt.op_obj_invoke(
                {"ref": sub_ref, "method": "update_from_response", "args": [{"prompt_tokens": 1}], "kwargs": {}}
            )
    finally:
        rt.op_shutdown({})
        rt.loop.call_soon_threadsafe(rt.loop.stop)


@pytest.mark.parametrize(
    "exc",
    [
        LookupError("plugin host object 99 was released"),
        PluginHostUnavailable("the plugin host is not running"),
    ],
)
def test_turn_usage_degrades_gracefully_when_hosted_compressor_is_released(tmp_path, monkeypatch, caplog, exc) -> None:
    """A transient plugin host LookupError/PluginHostUnavailable in compressor accounting must warn, not abort the turn."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from agent import turn_usage
    from run_agent import AIAgent

    class _BrokenHostedCompressor:
        _verify_compaction_cleared_threshold = False
        _context_probed = False
        awaiting_real_usage_after_compression = True

        def update_from_response(self, _usage: dict) -> None:
            raise exc

        @property
        def threshold_tokens(self) -> int:
            raise exc

    agent = AIAgent(
        api_key="k",
        base_url="https://inference-api.nousresearch.com/v1",
        provider="nous",
        api_mode="chat_completions",
        model="anthropic/claude-fable-5.1",
        session_id="cron-turn",
        platform="cli",
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        save_trajectories=False,
        enabled_toolsets=["file"],
    )
    try:
        agent.context_compressor = _BrokenHostedCompressor()
        resp = SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=120,
                completion_tokens=30,
                total_tokens=150,
                prompt_tokens_details=None,
                completion_tokens_details=None,
            ),
            id="resp-1",
            model="anthropic/claude-fable-5.1",
        )
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="agent.conversation_loop"):
            outcome = turn_usage.record_response_usage(
                agent,
                resp,
                messages=[{"role": "user", "content": "ping"}],
                api_call_count=1,
                api_duration=0.1,
                compression_attempts=1,
                max_compression_attempts=3,
            )
            # Also verify no-usage path does not abort when awaiting_real_usage_after_compression is set.
            turn_usage.record_response_usage(
                agent,
                SimpleNamespace(usage=None),
                messages=[{"role": "user", "content": "ping"}],
                api_call_count=2,
                api_duration=0.1,
                compression_attempts=1,
                max_compression_attempts=3,
            )
    finally:
        agent.close()

    assert outcome.compression_attempts == 1
    assert agent.session_api_calls == 2
    assert agent.session_total_tokens == 150
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings, "Expected a WARNING log when hosted compressor raises LookupError/PluginHostUnavailable"
    api_lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("API call #1:")]
    assert len(api_lines) == 1 and "in=120 out=30 total=150" in api_lines[0]
