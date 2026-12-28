"""GAP A (redact_withheld), GAP C (80-char log preview), and :8642 ResponseStore secret-guard tests."""

from __future__ import annotations

import importlib
import json
import logging
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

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

agent_turn_context = importlib.import_module("agent.turn_context")
agent_redact = importlib.import_module("agent.redact")
api_openai_routes = importlib.import_module("gateway.platforms.api_server_openai_routes")

assert Path(agent_turn_context.__file__).resolve().is_relative_to(WORKTREE_ROOT)
assert Path(agent_redact.__file__).resolve().is_relative_to(WORKTREE_ROOT)
assert Path(api_openai_routes.__file__).resolve().is_relative_to(WORKTREE_ROOT)

from agent.turn_context import (  # noqa: E402
    PRE_LLM_BLOCK_EXIT_REASON,
    PRE_LLM_BLOCK_WITHHELD_PROMPT,
    _withhold_blocked_prompt,
)
from gateway.config import Platform, PlatformConfig  # noqa: E402
from gateway.platforms.api_server import APIServerAdapter  # noqa: E402
from gateway.session import SessionSource  # noqa: E402
from gateway.session_authority import LiveSession, SessionAuthority  # noqa: E402
from persistence_assembly import open_persistence, profile_scope  # noqa: E402
from run_agent import AIAgent  # noqa: E402
from session_rules.turns import withheld_prompt_text  # noqa: E402
from tests.fixtures.storage_read import conversation  # noqa: E402


GUIDE_MSG = (
    "Secret detected in chat prompt. Rotate this credential immediately and store it via "
    "vw_run.py --from-stdin (see docs/vaultwarden-developer-onboarding-manual.html)."
)


def _synthetic_sk() -> str:
    return "sk-" + "proj-" + ("z8Km4Q" * 6)


class _ZeroCallProvider(BaseHTTPRequestHandler):
    requests_seen: list[dict] = []

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        parsed = json.loads(raw)
        if "messages" in parsed:
            type(self).requests_seen.append(parsed)
        payload = json.dumps(
            {
                "id": "m",
                "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "UNEXPECTED-LLM-CALL"},
                        "finish_reason": "stop",
                    }
                ],
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object, **kwargs: object) -> None:
        pass


@pytest.fixture()
def provider_url():
    _ZeroCallProvider.requests_seen = []
    srv = HTTPServer(("127.0.0.1", 0), _ZeroCallProvider)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def _make_agent(provider_url: str, store, *, session_id: str = "s-secret-guard") -> AIAgent:
    return AIAgent(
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
        platform="cli",
        session_db=store,
        persistence=store,
        session_id=session_id,
    )


def test_worktree_import_guard() -> None:
    assert Path(agent_turn_context.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert Path(agent_redact.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert Path(api_openai_routes.__file__).resolve().is_relative_to(WORKTREE_ROOT)


def test_gap_a_and_gap_c_scrub_withheld_prompt_and_turn_start_log_preview(
    provider_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """GAP A + GAP C: even with HERMES_REDACT_SECRETS disabled, force=True redacts the 80-char
    turn-start log preview (including boundary-straddling tokens) and scrubs
    display_metadata[WITHHELD_PROMPT] in state.db when pre_llm_call returns redact_withheld=True."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from hermes_cli import plugins

    plugins.discover_plugins(force=True)
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", False)

    secret = _synthetic_sk()
    secret_body = secret[10:-4]
    prompt = ("X" * 52) + f" OPENAI_API_KEY={secret}"

    caplog.set_level(logging.INFO, logger="agent.turn_context")
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        verdicts = [{"action": "block", "message": GUIDE_MSG, "redact_withheld": True}]
        with patch(
            "hermes_cli.plugins.invoke_hook",
            side_effect=lambda hook, **kw: list(verdicts) if hook == "pre_llm_call" else [],
        ):
            result = _make_agent(provider_url, store).run_conversation(
                prompt,
                conversation_history=[],
                task_id="task-gap-ac",
            )

        assert _ZeroCallProvider.requests_seen == []
        assert result["turn_exit_reason"] == PRE_LLM_BLOCK_EXIT_REASON
        assert result["final_response"] == GUIDE_MSG
        assert result["api_calls"] == 0

        # GAP C: turn-start log preview never contains raw secret or boundary-truncated prefix body
        turn_logs = [r.getMessage() for r in caplog.records if "conversation turn:" in r.getMessage()]
        assert turn_logs, "Expected conversation turn INFO log record"
        for line in turn_logs:
            assert secret not in line
            assert secret[:14] not in line
            assert secret_body not in line

        # GAP A: state.db messages table and in-memory history carry zero raw secret bytes
        history = conversation(store, "s-secret-guard")
        assert [(m["role"], m["content"]) for m in history] == [
            ("user", PRE_LLM_BLOCK_WITHHELD_PROMPT),
            ("assistant", GUIDE_MSG),
        ]
        withheld = withheld_prompt_text(history[0])
        assert withheld is not None
        assert secret not in withheld
        assert secret_body not in withheld

        with sqlite3.connect(tmp_path / "state.db") as conn:
            rows = conn.execute(
                "SELECT role, content, api_content, display_metadata FROM messages WHERE session_id=?",
                ("s-secret-guard",),
            ).fetchall()
        serialized_rows = json.dumps(rows)
        assert secret not in serialized_rows
        assert secret_body not in serialized_rows
    finally:
        store.close()


def test_withhold_blocked_prompt_keeps_three_arg_default_for_non_secret_policy_blocks() -> None:
    """Calling _withhold_blocked_prompt without redact_withheld=True preserves existing 3-arg
    callers and non-secret policy display metadata."""
    plain = "look up CUSTOMER-ID-4242"
    row = {"role": "user", "content": plain}
    dummy_agent = SimpleNamespace(
        _session_db=None,
        _current_turn_message_uid=None,
        _persist_user_message_override=None,
    )
    _withhold_blocked_prompt(dummy_agent, row, plain)
    assert row["content"] == PRE_LLM_BLOCK_WITHHELD_PROMPT
    assert withheld_prompt_text(row) == plain


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["nonstream", "sse"])
async def test_api_server_response_store_records_zero_raw_blocked_secrets_on_pre_llm_veto(
    provider_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: bool,
) -> None:
    """`:8642` HTTP API `/v1/responses` (with SessionAuthority compact_result active, both JSON
    and SSE streaming) must never echo or persist the raw blocked secret in ResponseStore."""
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from hermes_cli import plugins

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    plugins.discover_plugins(force=True)
    secret = _synthetic_sk()
    secret_body = secret[10:-4]

    store = open_persistence(profile_scope(home=tmp_path))
    epoch = store.runtime.begin_epoch(instance_id="api-guard-test")
    session_store = SessionStore(config=GatewayConfig(), sessions_dir=tmp_path / "sessions")
    session_store._db = store
    session_store._persistence_beside = lambda _pinned: store
    runner = SimpleNamespace(
        _draining=False,
        config=SimpleNamespace(multiplex_profiles=False),
        session_store=session_store,
        _adapter_for_source=lambda _src: adapter,
        _clear_durable_active_turn=lambda _ev: None,
    )
    authority = SessionAuthority(
        runner,
        profile_id="default",
        instance_id="api-guard-test",
        epoch=epoch,
        persistence=store,
    )
    runner.session_authority = authority
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": "api-test-token"}))
    adapter.gateway_runner = runner
    adapter._session_db = store

    async def _handle_message(event):
        from gateway.session_api_turn import api_execution
        from gateway.session_results import execution_result

        exec_ctx = api_execution.get()
        history = list((exec_ctx or {}).get("history") or [])
        sid = authority.physical_target(SimpleNamespace(profile_id=authority.profile_id, session_id="api-s")) if False else "api-veto-s"
        verdicts = [{"action": "block", "message": GUIDE_MSG, "redact_withheld": True}]
        with patch(
            "hermes_cli.plugins.invoke_hook",
            side_effect=lambda hook, **kw: list(verdicts) if hook == "pre_llm_call" else [],
        ):
            res = _make_agent(provider_url, store, session_id=sid).run_conversation(
                event.text,
                conversation_history=history,
                task_id="api-task",
            )
        execution_result.get()["result"] = res
        return res["final_response"]

    runner._handle_message = _handle_message

    app = web.Application()
    app.router.add_post("/v1/responses", adapter._handle_responses)
    app.router.add_get("/v1/responses/{response_id}", adapter._handle_get_response)

    headers = {"Authorization": "Bearer api-test-token"}
    try:
        async with TestClient(TestServer(app)) as client:
            resp = await client.post(
                "/v1/responses",
                headers=headers,
                json={"input": f"Deploy with OPENAI_API_KEY={secret}", "store": True, "stream": stream},
            )
            assert resp.status == 200
            raw_wire = await resp.text()
            assert secret not in raw_wire
            assert secret_body not in raw_wire
            assert "vw_run.py --from-stdin" in raw_wire

            if not stream:
                response_id = json.loads(raw_wire)["id"]
            else:
                response_id = None
                for line in raw_wire.splitlines():
                    if line.startswith("data: "):
                        frame = json.loads(line[6:])
                        if isinstance(frame.get("response"), dict) and frame["response"].get("id"):
                            response_id = frame["response"]["id"]
                assert response_id is not None

            stored = adapter._response_store.get(response_id)
            assert stored is not None
            stored_dump = json.dumps(stored)
            assert secret not in stored_dump
            assert secret_body not in stored_dump
            assert PRE_LLM_BLOCK_WITHHELD_PROMPT in stored_dump
    finally:
        adapter._close_cached_session_dbs()
        adapter._response_store.close()
        adapter._run_idempotency_store.close()
        store.close()
