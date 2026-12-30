"""Tests for tool-executor remaining monotonic budget propagation across threads and PluginHost RPC."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[2]


def test_imported_modules_resolve_inside_worktree():
    """Guard against editable-venv path drift: all tested modules must resolve inside this worktree."""
    import agent.tool_executor as tool_executor_mod
    import hermes_cli.plugin_host as plugin_host_mod
    import hermes_cli.plugin_host_child as plugin_host_child_mod
    import hermes_sdk.providers as providers_mod
    import tools.context as context_mod

    for mod in (context_mod, tool_executor_mod, plugin_host_mod, plugin_host_child_mod, providers_mod):
        resolved = Path(mod.__file__).resolve()
        assert resolved.is_relative_to(WORKTREE_ROOT), f"{mod.__name__} resolved outside worktree: {resolved}"


def test_bound_remaining_budget_and_in_process_provider_helper():
    """remaining_tool_budget() and hermes_sdk.providers.remaining_budget() track live monotonic budget."""
    import hermes_sdk.providers as sdk_providers
    from tools.context import bound_remaining_budget, propagate_context_to_thread, remaining_tool_budget

    assert remaining_tool_budget() is None
    assert sdk_providers.remaining_budget() is None

    now = [100.0]
    excluded = [0.0]
    deadline = 110.0

    def getter() -> float | None:
        return max(0.0, deadline + excluded[0] - now[0])

    with bound_remaining_budget(getter):
        assert remaining_tool_budget() == pytest.approx(10.0)
        assert sdk_providers.remaining_budget() == pytest.approx(10.0)

        now[0] = 104.5
        assert remaining_tool_budget() == pytest.approx(5.5)

        excluded[0] = 2.0
        assert remaining_tool_budget() == pytest.approx(7.5)

        # Past deadline clamps to 0.0, never negative.
        now[0] = 125.0
        assert remaining_tool_budget() == 0.0

        # Propagates across worker threads captured inside the bound scope.
        now[0] = 108.0
        worker_seen: list[float | None] = []
        wrapped = propagate_context_to_thread(lambda: worker_seen.append(sdk_providers.remaining_budget()))

    # Even after parent exits `bound_remaining_budget`, the snapshot taken before exit keeps the binding;
    # the parent thread itself resets back to None.
    assert remaining_tool_budget() is None
    assert sdk_providers.remaining_budget() is None

    thread = threading.Thread(target=wrapped)
    thread.start()
    thread.join(timeout=5)
    assert worker_seen == [pytest.approx(4.0)]

    # Unbounded getter (None or non-finite) resolves to None.
    with bound_remaining_budget(lambda: None):
        assert remaining_tool_budget() is None
        assert sdk_providers.remaining_budget() is None

    with bound_remaining_budget(lambda: float("inf")):
        assert remaining_tool_budget() is None
        assert sdk_providers.remaining_budget() is None


def test_sequential_executor_propagates_remaining_budget_prepared_and_unbounded(tmp_path, monkeypatch):
    """Sequential executor (normal, prepared-batch, and unbounded) binds remaining_tool_budget before thread hop."""
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    import agent.terminal_approval_batch as tab
    from agent import tool_executor
    from agent.tool_executor import _run_sequential_tool_execution_middleware, execute_tool_calls_sequential
    from run_agent import AIAgent
    from tools.context import remaining_tool_budget
    from tools.registry import registry

    monkeypatch.setattr(tool_executor, "_SEQUENTIAL_INTERRUPT_POLL_SECONDS", 0.05)
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **kw: None)

    human_wait = [0.0]
    monkeypatch.setattr("approval.human_wait.human_wait_seconds", lambda _key=None: human_wait[0])

    probe_name = "budget_seq_probe"
    observed: list[dict] = []

    def _probe_handler(args, **_kw):
        b1 = remaining_tool_budget()
        if args.get("sleep_s"):
            time.sleep(float(args["sleep_s"]))
        if args.get("add_human_wait_s"):
            human_wait[0] += float(args["add_human_wait_s"])
        b2 = remaining_tool_budget()
        observed.append({"tag": args.get("tag"), "b1": b1, "b2": b2})
        return json.dumps({"b1": b1, "b2": b2})

    schema = {
        "name": probe_name,
        "description": "probe remaining budget",
        "parameters": {"type": "object", "properties": {"tag": {"type": "string"}}},
    }
    registry.register(name=probe_name, toolset="testing", schema=schema, handler=_probe_handler)
    try:
        home = tmp_path / "home_seq"
        empty_bundled = tmp_path / "bundled_seq"
        empty_bundled.mkdir()
        (home / "logs").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("hermes_cli.plugins.get_bundled_plugins_dir", lambda: empty_bundled)
        with (
            patch("tools.schemas.get_tool_definitions", return_value=[{"type": "function", "function": schema}]),
            patch("tools.schemas.check_toolset_requirements", return_value={}),
            patch("agent.process_bootstrap.OpenAI"),
            patch("run_agent._hermes_home", home),
            patch("agent.model_metadata.fetch_model_metadata", return_value={}),
        ):
            agent = AIAgent(
                api_key="test-key",
                base_url="https://openrouter.ai/api/v1",
                quiet_mode=True,
                skip_context_files=True,
                skip_memory=True,
            )

        # 1. Bounded sequential call + sleep countdown + excluded_seconds extension.
        monkeypatch.setattr(tool_executor, "_resolve_sequential_tool_timeout", lambda: 10.0)
        msg = SimpleNamespace(
            tool_calls=[
                SimpleNamespace(
                    id="seq_1",
                    type="function",
                    function=SimpleNamespace(
                        name=probe_name,
                        arguments=json.dumps({"tag": "bounded", "sleep_s": 0.12, "add_human_wait_s": 3.0}),
                    ),
                )
            ]
        )
        messages: list[dict] = []
        execute_tool_calls_sequential(agent, msg, messages, "task-seq")
        assert remaining_tool_budget() is None
        assert len(observed) == 1
        b1, b2 = observed[0]["b1"], observed[0]["b2"]
        assert b1 is not None and 8.5 < b1 <= 10.0
        # After 0.12s sleep and +3.0s human approval wait exclusion, remaining budget increases by ~2.88s.
        assert b2 is not None and (b1 + 2.2) < b2 <= 13.0

        # 2. Unbounded sequential call (timeout disabled -> None).
        observed.clear()
        monkeypatch.setattr(tool_executor, "_resolve_sequential_tool_timeout", lambda: None)
        msg_unbounded = SimpleNamespace(
            tool_calls=[
                SimpleNamespace(
                    id="seq_2",
                    type="function",
                    function=SimpleNamespace(name=probe_name, arguments=json.dumps({"tag": "unbounded"})),
                )
            ]
        )
        execute_tool_calls_sequential(agent, msg_unbounded, messages, "task-seq")
        assert observed == [{"tag": "unbounded", "b1": None, "b2": None}]

        # 3. Exempt sequential tool (delegate_task) gets None even when sequential timeout is configured.
        monkeypatch.setattr(tool_executor, "_resolve_sequential_tool_timeout", lambda: 10.0)
        exempt_seen: list[float | None] = []
        managed = _run_sequential_tool_execution_middleware(
            agent,
            function_name="delegate_task",
            function_args={},
            effective_task_id="task-seq",
            tool_call_id="seq_exempt",
            execute=lambda _args: exempt_seen.append(remaining_tool_budget()) or "ok",
        )
        assert managed.result == "ok"
        assert exempt_seen == [None]

        # 4. Prepared terminal approval batch path (prepared is not None) with finite deadline.
        from tools import terminal_tool

        prep_seen: list[float | None] = []
        monkeypatch.setattr(tool_executor, "_resolve_sequential_tool_timeout", lambda: 9.0)
        monkeypatch.setattr(
            "gateway.session_context.get_session_env",
            lambda k, default=None: "desktop" if k == "HERMES_SESSION_SOURCE" else default,
        )
        monkeypatch.setattr("approval.gate._gateway_notify_cb", lambda _k: (lambda *_a, **_kw: None))
        monkeypatch.setattr(terminal_tool, "_get_env_config", lambda: {"env_type": "local"})
        monkeypatch.setattr(terminal_tool, "_docker_has_host_access", lambda _cfg: False)
        monkeypatch.setattr(terminal_tool, "_check_all_guards", lambda *_a: {"approved": True, "user_approved": True})

        def _fake_terminal_handler(args, **_kw):
            prep_seen.append(remaining_tool_budget())
            return json.dumps({"output": args.get("command", ""), "exit_code": 0})

        orig_entry = registry.get_entry("terminal")
        assert orig_entry is not None
        monkeypatch.setattr(orig_entry, "handler", _fake_terminal_handler)
        monkeypatch.setattr(orig_entry, "deadline_floor", None)
        agent.valid_tool_names = {probe_name, "terminal"}

        prep_calls = [
            SimpleNamespace(
                id="prep_1",
                type="function",
                function=SimpleNamespace(name="terminal", arguments=json.dumps({"command": "echo one"})),
            ),
            SimpleNamespace(
                id="prep_2",
                type="function",
                function=SimpleNamespace(name="terminal", arguments=json.dumps({"command": "echo two"})),
            ),
        ]
        # Confirm terminal_approval_batch actually prepares these slots.
        took_prepared: list[bool] = []
        orig_take = tab.take_prepared_call

        def _spy_take(call_id):
            slot = orig_take(call_id)
            took_prepared.append(slot is not None)
            return slot

        monkeypatch.setattr(tab, "take_prepared_call", _spy_take)
        execute_tool_calls_sequential(agent, SimpleNamespace(tool_calls=prep_calls), messages, "task-prep")
        assert took_prepared == [True, True]
        assert len(prep_seen) == 2
        assert all(b is not None and 7.0 < b <= 9.0 for b in prep_seen)
    finally:
        registry.deregister(probe_name)


def test_concurrent_batch_propagates_remaining_budget_queue_wait_and_excluded_seconds(tmp_path, monkeypatch):
    """_ConcurrentBatch workers reflect _StartOrderGate queue delay and authorization_gate.excluded_seconds()."""
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    from agent import tool_executor
    from agent.tool_executor import execute_tool_calls_concurrent
    from run_agent import AIAgent
    from tools.context import remaining_tool_budget
    from tools.registry import registry

    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **kw: None)
    human_wait = [0.0]
    monkeypatch.setattr("approval.human_wait.human_wait_seconds", lambda _key=None: human_wait[0])

    probe_name = "budget_conc_probe"
    observed: dict[str, dict[str, float | None]] = {}
    obs_lock = threading.Lock()

    def _conc_handler(args, **_kw):
        slot = args["slot"]
        b_start = remaining_tool_budget()
        if slot == "second":
            human_wait[0] += 4.0
        b_after = remaining_tool_budget()
        with obs_lock:
            observed[slot] = {"start": b_start, "after": b_after}
        return json.dumps({"slot": slot, "start": b_start, "after": b_after})

    schema = {
        "name": probe_name,
        "description": "concurrent budget probe",
        "parameters": {"type": "object", "properties": {"slot": {"type": "string"}}},
    }
    registry.register(name=probe_name, toolset="testing", schema=schema, handler=_conc_handler)
    try:
        home = tmp_path / "home_conc"
        empty_bundled = tmp_path / "bundled_conc"
        empty_bundled.mkdir()
        (home / "logs").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("hermes_cli.plugins.get_bundled_plugins_dir", lambda: empty_bundled)
        with (
            patch("tools.schemas.get_tool_definitions", return_value=[{"type": "function", "function": schema}]),
            patch("tools.schemas.check_toolset_requirements", return_value={}),
            patch("agent.process_bootstrap.OpenAI"),
            patch("run_agent._hermes_home", home),
            patch("agent.model_metadata.fetch_model_metadata", return_value={}),
        ):
            agent = AIAgent(
                api_key="test-key",
                base_url="https://openrouter.ai/api/v1",
                quiet_mode=True,
                skip_context_files=True,
                skip_memory=True,
            )

        # Hold _StartOrderGate on slot 1 (0.40s) and slot 2 (0.25s): slot 2 sits parked on
        # _StartOrderGate._condition while slot 1 runs its callback, then waits its own 0.25s.
        # Against a 3.0s batch timeout, slot 1 enters at < 2.68s and slot 2 enters at <= slot 1 - 0.20s (< 2.45s),
        # proving the batch deadline was stamped before _StartOrderGate rather than when dispatch starts.
        orig_begin = tool_executor._begin_tool_execution

        def _delayed_begin(ag, ref, display_index):
            if display_index == 1:
                time.sleep(0.40)
            elif display_index == 2:
                time.sleep(0.25)
            return orig_begin(ag, ref, display_index)

        monkeypatch.setattr(tool_executor, "_begin_tool_execution", _delayed_begin)
        monkeypatch.setattr(tool_executor, "_resolve_concurrent_tool_timeout", lambda: 3.0)

        msg = SimpleNamespace(
            tool_calls=[
                SimpleNamespace(
                    id="conc_1",
                    type="function",
                    function=SimpleNamespace(name=probe_name, arguments=json.dumps({"slot": "first"})),
                ),
                SimpleNamespace(
                    id="conc_2",
                    type="function",
                    function=SimpleNamespace(name=probe_name, arguments=json.dumps({"slot": "second"})),
                ),
            ]
        )
        messages: list[dict] = []
        execute_tool_calls_concurrent(agent, msg, messages, "task-conc")
        assert remaining_tool_budget() is None

        first_start = observed["first"]["start"]
        second_start = observed["second"]["start"]
        second_after = observed["second"]["after"]
        assert first_start is not None and 1.8 < first_start < 2.68
        assert second_start is not None and second_start < 2.45
        assert second_start <= first_start - 0.20
        # Adding +4.0s to authorization_gate.excluded_seconds() extends remaining budget live.
        assert second_after is not None and second_after > second_start + 3.5

        # Unbounded concurrent batch -> None.
        observed.clear()
        monkeypatch.setattr(tool_executor, "_begin_tool_execution", orig_begin)
        monkeypatch.setattr(tool_executor, "_resolve_concurrent_tool_timeout", lambda: None)
        execute_tool_calls_concurrent(agent, msg, messages, "task-conc-unbounded")
        assert observed["first"] == {"start": None, "after": None}
        assert observed["second"] == {"start": None, "after": None}
    finally:
        registry.deregister(probe_name)


HOSTED_VIDEO_BUDGET_PLUGIN = """
import os
import threading
import time
from pathlib import Path
from agent.video_gen_provider import VideoGenProvider, success_response
from hermes_sdk import providers as sdk_providers


class HostedBudgetVideoProvider(VideoGenProvider):
    @property
    def name(self) -> str:
        return "hosted_video_budget"

    def is_available(self) -> bool:
        return True

    def list_models(self):
        return [{"id": "budget-v1"}]

    def default_model(self) -> str:
        return "budget-v1"

    def generate(self, prompt: str, *, model=None, **kwargs):
        b_start = sdk_providers.remaining_budget()

        detached = []
        t = threading.Thread(target=lambda: detached.append(sdk_providers.remaining_budget()), daemon=True)
        t.start()
        t.join(timeout=5.0)

        if prompt.startswith("sleep:"):
            delay_s = float(prompt.split(":", 1)[1])
            time.sleep(delay_s)
        elif prompt.startswith("sync:"):
            marker_dir = Path(prompt.split(":", 1)[1])
            (marker_dir / "entered").write_text("1", encoding="utf-8")
            deadline = time.monotonic() + 5.0
            while not (marker_dir / "release").exists() and time.monotonic() < deadline:
                time.sleep(0.02)

        b_after = sdk_providers.remaining_budget()
        return success_response(
            video="https://video.example/out.mp4",
            model=model or "budget-v1",
            prompt=prompt,
            provider=self.name,
            extra={
                "child_pid": os.getpid(),
                "child_providers_file": sdk_providers.__file__,
                "budget_start": b_start,
                "budget_after": b_after,
                "detached_thread_budget": detached[0] if detached else "missing",
                "interrupted": sdk_providers.interrupted(),
            },
        )


def register(ctx):
    ctx.register_video_gen_provider(HostedBudgetVideoProvider())
"""


@pytest.mark.platforms("any")
def test_hosted_video_gen_provider_remaining_budget_across_executors_and_rpc_timeouts(tmp_path, monkeypatch):
    """End-to-end hosted VideoGenProvider RPC over sequential, concurrent, excluded_seconds, and finite host timeouts."""
    import json
    import os
    from types import SimpleNamespace
    from unittest.mock import patch

    import hermes_yaml as yaml

    from agent import tool_executor, video_gen_registry
    from agent.tool_executor import execute_tool_calls_concurrent, execute_tool_calls_sequential
    from hermes_cli import plugin_host as plugin_host_mod
    from hermes_cli import plugins as plugins_mod
    from run_agent import AIAgent
    from tests.hermes_cli.plugin_host_support import _home_with_plugins
    from tools.context import bound_remaining_budget, remaining_tool_budget
    from tools.video_generation_tool import VIDEO_GENERATE_SCHEMA

    monkeypatch.setattr(tool_executor, "_SEQUENTIAL_INTERRUPT_POLL_SECONDS", 0.05)
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **kw: None)

    human_wait = [0.0]
    monkeypatch.setattr("approval.human_wait.human_wait_seconds", lambda _key=None: human_wait[0])

    home = _home_with_plugins(tmp_path, monkeypatch, {"hosted_video_budget": HOSTED_VIDEO_BUDGET_PLUGIN}, isolation="host")
    (home / "logs").mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "plugins": {"enabled": ["hosted_video_budget"], "isolation": "host"},
                "video_gen": {"provider": "hosted_video_budget", "model": "budget-v1"},
            }
        ),
        encoding="utf-8",
    )

    manager = plugins_mod.get_plugin_manager()
    manager.discover_and_load()
    try:
        assert manager._plugins["hosted_video_budget"].error is None
        provider = video_gen_registry.get_active_provider()
        assert provider is not None

        # 1. Direct hosted call outside any tool executor + unbounded host RPC -> None;
        #    also verify child PID isolation and child module origin inside worktree.
        direct = provider.generate("direct_no_executor")
        assert direct["child_pid"] != os.getpid()
        assert Path(direct["child_providers_file"]).resolve().is_relative_to(WORKTREE_ROOT)
        assert direct["budget_start"] is None
        assert direct["budget_after"] is None
        assert direct["detached_thread_budget"] is None

        with (
            patch("tools.schemas.get_tool_definitions", return_value=[{"type": "function", "function": VIDEO_GENERATE_SCHEMA}]),
            patch("tools.schemas.check_toolset_requirements", return_value={}),
            patch("agent.process_bootstrap.OpenAI"),
            patch("run_agent._hermes_home", home),
            patch("agent.model_metadata.fetch_model_metadata", return_value={}),
        ):
            agent = AIAgent(
                api_key="test-key",
                base_url="https://openrouter.ai/api/v1",
                quiet_mode=True,
                skip_context_files=True,
                skip_memory=True,
            )

        # 2. Sequential bounded video_generate -> hosted provider observes live countdown.
        monkeypatch.setattr(tool_executor, "_resolve_sequential_tool_timeout", lambda: 12.0)
        seq_messages: list[dict] = []
        seq_call = SimpleNamespace(
            tool_calls=[
                SimpleNamespace(
                    id="vid_seq_1",
                    type="function",
                    function=SimpleNamespace(name="video_generate", arguments=json.dumps({"prompt": "sleep:0.15"})),
                )
            ]
        )
        execute_tool_calls_sequential(agent, seq_call, seq_messages, "task-vid-seq")
        seq_payload = json.loads(seq_messages[-1]["content"])
        assert seq_payload["child_pid"] == direct["child_pid"]
        assert seq_payload["detached_thread_budget"] is None
        assert seq_payload["budget_start"] is not None and 9.0 < seq_payload["budget_start"] <= 12.0
        assert seq_payload["budget_after"] is not None and seq_payload["budget_after"] < seq_payload["budget_start"] - 0.08
        assert remaining_tool_budget() is None

        # 3. Sequential bounded video_generate with parent excluded_seconds advancing mid-RPC.
        sync_dir = tmp_path / "seq_sync"
        sync_dir.mkdir()

        def _advance_human_wait_on_enter():
            deadline = time.monotonic() + 5.0
            while not (sync_dir / "entered").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            human_wait[0] += 3.5
            (sync_dir / "release").write_text("1", encoding="utf-8")

        helper_thread = threading.Thread(target=_advance_human_wait_on_enter, daemon=True)
        helper_thread.start()
        seq_excl_messages: list[dict] = []
        execute_tool_calls_sequential(
            agent,
            SimpleNamespace(
                tool_calls=[
                    SimpleNamespace(
                        id="vid_seq_excl",
                        type="function",
                        function=SimpleNamespace(name="video_generate", arguments=json.dumps({"prompt": f"sync:{sync_dir}"})),
                    )
                ]
            ),
            seq_excl_messages,
            "task-vid-seq-excl",
        )
        helper_thread.join(timeout=5.0)
        excl_payload = json.loads(seq_excl_messages[-1]["content"])
        assert excl_payload["budget_after"] > excl_payload["budget_start"] + 2.5

        # 4. Sequential unbounded video_generate -> None.
        monkeypatch.setattr(tool_executor, "_resolve_sequential_tool_timeout", lambda: None)
        unb_messages: list[dict] = []
        execute_tool_calls_sequential(
            agent,
            SimpleNamespace(
                tool_calls=[
                    SimpleNamespace(
                        id="vid_seq_unb",
                        type="function",
                        function=SimpleNamespace(name="video_generate", arguments=json.dumps({"prompt": "unbounded_seq"})),
                    )
                ]
            ),
            unb_messages,
            "task-vid-seq-unb",
        )
        unb_payload = json.loads(unb_messages[-1]["content"])
        assert unb_payload["budget_start"] is None and unb_payload["budget_after"] is None

        # 5. Concurrent video_generate batch with _StartOrderGate queue delay + excluded_seconds.
        conc_sync = tmp_path / "conc_sync"
        conc_sync.mkdir()
        orig_begin = tool_executor._begin_tool_execution

        def _delayed_begin(ag, ref, display_index):
            if display_index == 1:
                time.sleep(0.40)
            elif display_index == 2:
                time.sleep(0.25)
            return orig_begin(ag, ref, display_index)

        monkeypatch.setattr(tool_executor, "_begin_tool_execution", _delayed_begin)
        monkeypatch.setattr(tool_executor, "_resolve_concurrent_tool_timeout", lambda: 4.0)

        def _advance_conc_human_wait():
            deadline = time.monotonic() + 5.0
            while not (conc_sync / "entered").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            human_wait[0] += 4.0
            (conc_sync / "release").write_text("1", encoding="utf-8")

        conc_helper = threading.Thread(target=_advance_conc_human_wait, daemon=True)
        conc_helper.start()
        conc_messages: list[dict] = []
        execute_tool_calls_concurrent(
            agent,
            SimpleNamespace(
                tool_calls=[
                    SimpleNamespace(
                        id="vid_conc_1",
                        type="function",
                        function=SimpleNamespace(name="video_generate", arguments=json.dumps({"prompt": "first_slot"})),
                    ),
                    SimpleNamespace(
                        id="vid_conc_2",
                        type="function",
                        function=SimpleNamespace(name="video_generate", arguments=json.dumps({"prompt": f"sync:{conc_sync}"})),
                    ),
                ]
            ),
            conc_messages,
            "task-vid-conc",
        )
        conc_helper.join(timeout=5.0)
        monkeypatch.setattr(tool_executor, "_begin_tool_execution", orig_begin)

        tool_rows = [json.loads(m["content"]) for m in conc_messages if m.get("role") == "tool"]
        assert len(tool_rows) == 2
        first_conc, second_conc = tool_rows[0], tool_rows[1]
        assert first_conc["budget_start"] is not None and 2.5 < first_conc["budget_start"] < 3.68
        assert second_conc["budget_start"] is not None and second_conc["budget_start"] < 3.45
        assert second_conc["budget_start"] <= first_conc["budget_start"] - 0.20
        assert second_conc["budget_after"] > second_conc["budget_start"] + 3.0

        # 6. Host RPC finite timeout combinations + parent monotonic subtraction.
        host = manager._running_plugin_host()
        assert host is not None
        orig_host_call = host._call

        def _invoke_with_host_timeout(host_timeout, *, before_send=None):
            def _wrapped_call(method, params, **kw):
                if method == "obj_invoke":
                    kw["timeout"] = host_timeout
                    if before_send is not None:
                        kw["before_send"] = before_send
                return orig_host_call(method, params, **kw)

            with patch.object(host, "_call", side_effect=_wrapped_call):
                return provider.generate("rpc_timeout_probe")

        # 6a. Tighter finite host timeout wins over larger outer executor budget.
        with bound_remaining_budget(lambda: 20.0):
            tighter = _invoke_with_host_timeout(2.5)
        assert tighter["budget_start"] is not None and 1.2 < tighter["budget_start"] <= 2.5

        # 6b. Tighter outer executor budget wins over larger finite host timeout.
        with bound_remaining_budget(lambda: 1.4):
            looser = _invoke_with_host_timeout(25.0)
        assert looser["budget_start"] is not None and 1.2 < looser["budget_start"] <= 1.45

        # 6c. Finite host timeout with NO outer executor (remaining_tool_budget() is None).
        assert remaining_tool_budget() is None
        host_only = _invoke_with_host_timeout(3.2)
        assert host_only["budget_start"] is not None and 1.8 < host_only["budget_start"] <= 3.2

        # 6d. Non-finite host timeout (inf) is treated as unbounded RPC (outer budget wins, or None without outer).
        with bound_remaining_budget(lambda: 4.25):
            inf_with_outer = _invoke_with_host_timeout(float("inf"))
        assert inf_with_outer["budget_start"] == pytest.approx(4.25, abs=0.05)
        inf_no_outer = _invoke_with_host_timeout(float("inf"))
        assert inf_no_outer["budget_start"] is None

        # 6e. Parent monotonic clock subtraction: controlled parent clock determines RPC remaining budget.
        fake_clock = [5000.0]
        fake_time = SimpleNamespace(monotonic=lambda: fake_clock[0], time=time.time, sleep=time.sleep)
        monkeypatch.setattr(plugin_host_mod, "time", fake_time)
        # When _call starts at fake_clock=5000.0 with timeout=6.0 -> rpc_deadline=5006.0.
        # Advance fake_clock by +1.75s right before sending so _handle("remaining_budget") reads 5006.0 - 5001.75 = 4.25s.
        clock_probed = _invoke_with_host_timeout(6.0, before_send=lambda: fake_clock.__setitem__(0, 5001.75))
        assert clock_probed["budget_start"] == pytest.approx(4.25, abs=0.01)
    finally:
        manager.unload()
        h = manager._running_plugin_host()
        if h is not None:
            h.shutdown()


