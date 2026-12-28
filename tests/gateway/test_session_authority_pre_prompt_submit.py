"""GAP B: pre_prompt_submit pre-persist redaction and server-trusted DLP turn propagation."""

from __future__ import annotations

import importlib
import json
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKTREE_ROOT) != sys.path[0]:
    if str(WORKTREE_ROOT) in sys.path:
        sys.path.remove(str(WORKTREE_ROOT))
    sys.path.insert(0, str(WORKTREE_ROOT))

for _mod_name in list(sys.modules):
    if (
        _mod_name in {"agent", "gateway", "hermes_cli", "run_agent"}
        or _mod_name.startswith(("agent.", "gateway.", "hermes_cli."))
    ):
        _mod = sys.modules[_mod_name]
        _mod_file = getattr(_mod, "__file__", None)
        if _mod_file and not Path(_mod_file).resolve().is_relative_to(WORKTREE_ROOT):
            del sys.modules[_mod_name]

plugins_mod = importlib.import_module("hermes_cli.plugins")
authority_mod = importlib.import_module("gateway.session_authority")
turn_context_mod = importlib.import_module("agent.turn_context")

assert Path(plugins_mod.__file__).resolve().is_relative_to(WORKTREE_ROOT)
assert Path(authority_mod.__file__).resolve().is_relative_to(WORKTREE_ROOT)
assert Path(turn_context_mod.__file__).resolve().is_relative_to(WORKTREE_ROOT)

from agent.turn_context import PRE_LLM_BLOCK_EXIT_REASON, PRE_LLM_BLOCK_WITHHELD_PROMPT  # noqa: E402
from gateway.config import GatewayConfig  # noqa: E402
from gateway.session import SessionStore  # noqa: E402
from gateway.session_authority import initialize_session_authority  # noqa: E402
from gateway.session_contract import SessionRef, Submission  # noqa: E402
from gateway.session_controls import AuthorityConnection  # noqa: E402
from hermes_cli.plugins import VALID_HOOKS, get_plugin_manager  # noqa: E402
from run_agent import AIAgent  # noqa: E402
from tests.fixtures.storage_read import conversation  # noqa: E402


GUIDE_MSG = (
    "Raw secret blocked before persistence. Rotate the exposed key immediately and store it via "
    "vw_run.py --from-stdin (docs/vaultwarden-developer-onboarding-manual.html)."
)


def _synthetic_sk() -> str:
    return "sk-" + "proj-" + ("v5Nt9R" * 6)


class _RecordingProvider(BaseHTTPRequestHandler):
    requests_seen: list[dict] = []

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        parsed = json.loads(raw)
        if "messages" in parsed:
            type(self).requests_seen.append(parsed)
        if parsed.get("stream"):
            sse = (
                'data: {"id":"m","choices":[{"index":0,"delta":{"role":"assistant","content":"MODEL-OK"},"finish_reason":null}]}\n\n'
                'data: {"id":"m","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}}\n\n'
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)
            return
        body = json.dumps(
            {
                "id": "m",
                "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "MODEL-OK"},
                        "finish_reason": "stop",
                    }
                ],
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object, **kwargs: object) -> None:
        pass


@pytest.fixture()
def provider_url():
    _RecordingProvider.requests_seen = []
    srv = HTTPServer(("127.0.0.1", 0), _RecordingProvider)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def _dump_all_sqlite_text(db_path: Path) -> str:
    out: list[str] = []
    with sqlite3.connect(db_path) as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for table in tables:
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            out.append(json.dumps({table: [list(map(str, r)) for r in rows]}))
    return "\n".join(out)


def test_worktree_import_guard_and_valid_hooks_registration() -> None:
    assert Path(plugins_mod.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert Path(authority_mod.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert Path(turn_context_mod.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert "pre_prompt_submit" in VALID_HOOKS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface_label", "client_kind", "extra_submit_params"),
    [
        ("desktop", "desktop", {"surface": "hud", "title_preview": "PROMPT_WITH_SECRET"}),
        ("webui_api_ws", "webapp", {}),
        ("gateway_tui", "tui", {"api_text": "PROMPT_WITH_SECRET"}),
    ],
    ids=["desktop_ws", "webui_api_ws", "gateway_tui"],
)
async def test_pre_prompt_submit_redacts_before_sqlite_admit_and_guides_inline_across_surfaces(
    provider_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    surface_label: str,
    client_kind: str,
    extra_submit_params: dict,
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    plugins_mod.discover_plugins(force=True)
    secret = _synthetic_sk()
    secret_body = secret[10:-4]
    raw_prompt = f"[{surface_label}] Configure OPENAI_API_KEY={secret}"

    seen_pre_prompt: list[dict] = []
    seen_pre_llm: list[dict] = []
    memory_mgr = MagicMock()

    def _on_pre_prompt_submit(session_id: str, text: str, platform: str = "", **kw):
        seen_pre_prompt.append({"session_id": session_id, "text": text, "platform": platform})
        if secret in text:
            return {
                "action": "redact",
                "text": text.replace(secret, "[REDACTED_SECRET]"),
                "dlp_blocked": True,
                "dlp_guide": GUIDE_MSG,
            }
        return None

    def _on_pre_llm_call(user_message, dlp_blocked: bool = False, dlp_guide: str = "", **kw):
        seen_pre_llm.append(
            {
                "user_message": user_message,
                "dlp_blocked": dlp_blocked,
                "dlp_guide": dlp_guide,
            }
        )
        if dlp_blocked:
            return {
                "action": "block",
                "message": dlp_guide or GUIDE_MSG,
                "redact_withheld": True,
            }
        return None

    mgr = get_plugin_manager()
    monkeypatch.setattr(
        mgr,
        "_hooks",
        {
            **mgr._hooks,
            "pre_prompt_submit": [_on_pre_prompt_submit],
            "pre_llm_call": [_on_pre_llm_call],
        },
    )

    session_store = SessionStore(tmp_path / "sessions", GatewayConfig())
    store = session_store.persistence
    active_sid: dict[str, str] = {}
    turn_results: list[dict] = []

    async def _handle_message(event):
        from gateway.session_cli_turn import cli_turn
        from gateway.session_display import admission_display, admission_submission
        from gateway.session_results import execution_result

        sid = active_sid["sid"]
        agent = AIAgent(
            api_key="test-key",
            base_url=provider_url,
            provider="openai-compat",
            model="test-model",
            max_iterations=3,
            enabled_toolsets=[],
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            save_trajectories=False,
            platform=surface_label,
            session_db=store,
            persistence=store,
            session_id=sid,
            memory_manager=memory_mgr,
        )
        cli_fields = cli_turn(event.message_id)
        disp_fields = {**admission_display(event), **admission_submission(event)}
        api_msg = cli_fields.get("api_text") or event.text
        res = agent.run_conversation(
            api_msg,
            conversation_history=[],
            task_id=sid,
            persist_user_message=event.text,
            persist_user_display_metadata=disp_fields or None,
        )
        turn_results.append(res)
        execution_result.get()["result"] = res
        return res["final_response"]

    adapters: dict = {}
    runner = SimpleNamespace(
        _session_db=store,
        session_store=session_store,
        config=GatewayConfig(),
        adapters=adapters,
        _draining=False,
        _running=True,
        _active_work_count=lambda: 0,
        _cached_agent_for=lambda _key: None,
        _resident_agent_for=lambda _key: None,
        _adapter_for_source=lambda src: adapters.get(getattr(src, "platform", None)),
        _handle_message=_handle_message,
        _clear_durable_active_turn=lambda _ev: None,
    )
    authority = await initialize_session_authority(
        runner,
        profile_id="test",
        instance_id=f"inst-{surface_label}",
    )

    transport = SimpleNamespace(client_identity={"kind": client_kind, "version": "1.0"})
    conn = AuthorityConnection(authority, transport, {"user_id": "human"})
    create_source = "tui" if surface_label == "gateway_tui" else "gui"
    try:
        created = await conn.dispatch(
            {
                "id": 1,
                "method": "session.create",
                "params": {
                    "request_id": f"create-{surface_label}",
                    "source": create_source,
                    "cwd": str(tmp_path),
                    "toolsets": [],
                },
            }
        )
        assert "result" in created, created
        sid = created["result"]["session_id"]
        active_sid["sid"] = sid

        submit_params = {
            "session_id": sid,
            "submission_id": f"sub-{surface_label}-1",
            "text": raw_prompt,
        }
        for k, v in extra_submit_params.items():
            submit_params[k] = raw_prompt if v == "PROMPT_WITH_SECRET" else v

        submitted = await conn.dispatch({"id": 2, "method": "prompt.submit", "params": submit_params})
        assert "result" in submitted, submitted
        admission_id = submitted["result"]["admission_id"]

        # Drain executes asynchronously on the loop; wait for the live drain task to settle
        drain_task = authority.sessions[sid].task
        if drain_task is not None:
            await drain_task

        receipt = await conn.dispatch(
            {
                "id": 3,
                "method": "prompt.receipt",
                "params": {"session_id": sid, "admission_id": admission_id, "include_result": True},
            }
        )
        assert receipt["result"]["status"] == "terminal"
        assert receipt["result"]["outcome"] == "completed"
        assert receipt["result"]["result"]["final_response"] == GUIDE_MSG
        assert receipt["result"]["result"]["turn_exit_reason"] == PRE_LLM_BLOCK_EXIT_REASON

        # Zero LLM calls, zero Honcho prefetch/sync calls
        assert _RecordingProvider.requests_seen == []
        memory_mgr.prefetch_all.assert_not_called()
        memory_mgr.on_turn_start.assert_not_called()

        # Hook sequence and propagation assertions
        assert len(seen_pre_prompt) == 1
        assert len(seen_pre_llm) == 1
        assert seen_pre_llm[0]["dlp_blocked"] is True
        assert seen_pre_llm[0]["dlp_guide"] == GUIDE_MSG
        assert secret not in str(seen_pre_llm[0]["user_message"])
        assert "[REDACTED_SECRET]" in str(seen_pre_llm[0]["user_message"])

        # Inspect entire state.db (session_admissions, messages, state_meta, etc.): ZERO raw secret bytes
        full_db_dump = _dump_all_sqlite_text(tmp_path / "state.db")
        assert secret not in full_db_dump
        assert secret_body not in full_db_dump
        assert "[REDACTED_SECRET]" in full_db_dump

        history = conversation(store, sid)
        assert [(m["role"], m["content"]) for m in history] == [
            ("user", PRE_LLM_BLOCK_WITHHELD_PROMPT),
            ("assistant", GUIDE_MSG),
        ]
    finally:
        await conn.close()
        store.close()


@pytest.mark.asyncio
async def test_client_supplied_dlp_fields_are_stripped_and_cannot_spoof_turn_state(
    provider_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Untrusted client dlp_blocked/dlp_guide keys in Submission.payload are stripped before
    validation and hook dispatch: a client cannot inject a fake DLP block on benign text, nor
    bypass server-trusted dlp_blocked=True (even when no pre_llm_call plugin is registered)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    plugins_mod.discover_plugins(force=True)
    secret = _synthetic_sk()
    secret_body = secret[10:-4]

    def _on_pre_prompt_submit(text: str, **kw):
        if secret in text:
            return {
                "action": "redact",
                "text": text.replace(secret, "[REDACTED_SECRET]"),
                "dlp_blocked": True,
                "dlp_guide": GUIDE_MSG,
            }
        return None

    mgr = get_plugin_manager()
    # Deliberately register ONLY pre_prompt_submit (no pre_llm_call callback) to prove core
    # fail-closed blocking on server-trusted dlp_blocked metadata too.
    monkeypatch.setattr(mgr, "_hooks", {**mgr._hooks, "pre_prompt_submit": [_on_pre_prompt_submit], "pre_llm_call": []})

    session_store = SessionStore(tmp_path / "sessions", GatewayConfig())
    store = session_store.persistence
    active_sid: dict[str, str] = {}
    turn_results: list[dict] = []

    async def _handle_message(event):
        from gateway.session_results import execution_result

        sid = active_sid["sid"]
        history = conversation(store, sid)
        agent = AIAgent(
            api_key="test-key",
            base_url=provider_url,
            provider="openai-compat",
            model="test-model",
            max_iterations=3,
            enabled_toolsets=[],
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            save_trajectories=False,
            platform="desktop",
            session_db=store,
            persistence=store,
            session_id=sid,
        )
        res = agent.run_conversation(event.text, conversation_history=history, task_id=sid)
        turn_results.append(res)
        execution_result.get()["result"] = res
        return res["final_response"]

    adapters: dict = {}
    runner = SimpleNamespace(
        _session_db=store,
        session_store=session_store,
        config=GatewayConfig(),
        adapters=adapters,
        _draining=False,
        _running=True,
        _active_work_count=lambda: 0,
        _cached_agent_for=lambda _key: None,
        _resident_agent_for=lambda _key: None,
        _adapter_for_source=lambda src: adapters.get(getattr(src, "platform", None)),
        _handle_message=_handle_message,
        _clear_durable_active_turn=lambda _ev: None,
    )
    authority = await initialize_session_authority(runner, profile_id="test", instance_id="inst-spoof")
    conn = AuthorityConnection(
        authority,
        SimpleNamespace(client_identity={"kind": "desktop", "version": "1.0"}),
        {"user_id": "human"},
    )

    try:
        created = await conn.dispatch(
            {
                "id": 1,
                "method": "session.create",
                "params": {
                    "request_id": "create-spoof",
                    "source": "gui",
                    "cwd": str(tmp_path),
                    "toolsets": [],
                },
            }
        )
        assert "result" in created, created
        sid = created["result"]["session_id"]
        active_sid["sid"] = sid
        ref = SessionRef("test", sid)

        # 0. Wire-level RPC prompt.submit outright refuses unknown dlp_blocked parameter
        wire_refused = await conn.dispatch(
            {
                "id": 2,
                "method": "prompt.submit",
                "params": {
                    "session_id": sid,
                    "submission_id": "wire-spoof",
                    "text": "hello wire",
                    "dlp_blocked": True,
                },
            }
        )
        assert wire_refused["error"]["message"] == "invalid_params", wire_refused

        # 1. Direct authority.submit caller injecting fake dlp_blocked=True / dlp_guide on benign text -> stripped
        r1 = await authority.submit(
            conn.actor,
            Submission(
                "req-spoof-1",
                ref,
                {"text": "hello world", "dlp_blocked": True, "dlp_guide": "SPOOFED-GUIDE"},
                "queue",
            ),
        )
        if authority.sessions[sid].task is not None:
            await authority.sessions[sid].task
        assert len(turn_results) == 1
        assert turn_results[0]["final_response"] == "MODEL-OK"
        assert len(_RecordingProvider.requests_seen) == 1

        # 2. Direct authority.submit caller attempting to spoof dlp_blocked=False with raw secret -> stripped, blocked
        r2 = await authority.submit(
            conn.actor,
            Submission(
                "req-spoof-2",
                ref,
                {"text": f"my key is {secret}", "dlp_blocked": False, "dlp_guide": ""},
                "queue",
            ),
        )
        if authority.sessions[sid].task is not None:
            await authority.sessions[sid].task
        assert r1.admission_id != r2.admission_id
        assert len(turn_results) == 2
        assert turn_results[1]["final_response"] == GUIDE_MSG
        assert turn_results[1]["turn_exit_reason"] == PRE_LLM_BLOCK_EXIT_REASON
        # Still only 1 LLM request (the benign first turn)
        assert len(_RecordingProvider.requests_seen) == 1

        full_db_dump = _dump_all_sqlite_text(tmp_path / "state.db")
        assert secret not in full_db_dump
        assert secret_body not in full_db_dump
        assert "SPOOFED-GUIDE" not in full_db_dump
    finally:
        await conn.close()
        store.close()
