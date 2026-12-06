"""An explicit API provider must not depend on default-provider credentials (#159980)."""

from typing import Any
import json
from pathlib import Path

import pytest

from gateway.platforms.api_server import _ProviderAuthResolutionError
from tests.gateway.test_api_server import _make_routing_adapter, _patch_create_agent_runtime


@pytest.mark.parametrize("selection", ["request", "lock", "route", "override"])
def test_selected_provider_does_not_resolve_default_auth(monkeypatch, selection):
    captured = {}

    class FakeAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    _patch_create_agent_runtime(monkeypatch, captured, FakeAgent)

    def unavailable_default():
        pytest.fail("the unselected default provider must not resolve credentials")

    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs", unavailable_default)
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda: {
        "model": {"provider": "anthropic", "default": "default-model"}})
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", lambda provider, target_model=None: {
        "provider": provider, "api_key": "selected-only", "base_url": "http://127.0.0.1/v1",
        "api_mode": "chat_completions"})
    adapter = _make_routing_adapter({})
    monkeypatch.setattr(adapter, "_ensure_store", lambda: None)
    override = {"provider": "custom:selected", "model": "selected-model"} if selection == "override" else None
    monkeypatch.setattr(adapter, "_session_model_override_for", lambda *_: override)
    kwargs: dict[str, Any] = {"session_id": "selected-session"}
    if selection in {"request", "lock"}:
        kwargs.update(requested_provider="custom:selected", requested_model="selected-model",
                      confirmed_runtime_lock=selection == "lock")
    elif selection == "route":
        kwargs["route"] = {"provider": "custom:selected", "model": "selected-model"}

    adapter._create_agent(**kwargs)

    assert captured["provider"] == "custom:selected"
    assert captured["model"] == "selected-model"
    assert captured["api_key"] == "selected-only"


def test_real_selected_provider_resolves_with_unconfigured_default(tmp_path, monkeypatch):
    """Resolve real profile config and credentials, replacing only the final agent constructor."""
    import gateway.run as gateway_run
    from hermes_cli.runtime_provider import resolve_runtime_provider

    home = tmp_path / "profile"
    home.mkdir()
    config = {
        "model": {"provider": "anthropic", "default": "default-model"},
        "providers": {"selected": {
            "base_url": "http://127.0.0.1:18991/v1", "api_key": "selected-only",
            "model": "selected-model", "capabilities": {"openai_native_compaction": True}}}}
    (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # Confirm the independent default is genuinely unavailable in this isolated home.
    with pytest.raises(RuntimeError):
        gateway_run._resolve_runtime_agent_kwargs()
    selected = resolve_runtime_provider(requested="custom:selected", target_model="selected-model")
    captured = {}

    class FakeAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("run_agent.AIAgent", FakeAgent)
    monkeypatch.setattr("gateway.run.GatewayRunner._load_reasoning_config", staticmethod(lambda model="": {}))
    monkeypatch.setattr("gateway.run.GatewayRunner._load_fallback_model", staticmethod(lambda: None))
    monkeypatch.setattr("tools.toolsets._get_platform_tools", lambda *_: set())
    adapter = _make_routing_adapter({})
    monkeypatch.setattr(adapter, "_ensure_store", lambda: None)
    monkeypatch.setattr(adapter, "_session_model_override_for", lambda *_: None)

    adapter._create_agent(session_id="real-profile", requested_provider="custom:selected",
                          requested_model="selected-model")

    assert captured["model"] == "selected-model"
    assert captured["api_key"] == selected["api_key"] == "selected-only"
    assert captured["base_url"] == selected["base_url"]
    assert captured["requested_provider"] == "custom:selected"
    # The selected provider's own runtime flags reach the agent, not only its credentials.
    assert captured["capabilities"] == {"openai_native_compaction": True}


def _configure_ai_router_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "profile"
    home.mkdir()
    config = {
        "model": {
            "provider": "ai-router",
            "default": "cb-gemini-flash-default",
            "base_url": "http://192.168.100.110:20128/v1",
        },
        "providers": {
            "ai-router": {
                "base_url": "http://192.168.100.110:20128/v1",
                "api_key": "sk-ai-router-local",
            }
        },
    }
    (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-leaked-secret")
    return home


@pytest.mark.parametrize(
    "kwargs_extra, override",
    [
        ({"session_model": "cb-gemini-flash-high"}, None),
        ({"requested_model": "cb-gemini-flash-high"}, None),
        ({}, {"model": "cb-gemini-flash-high"}),
        ({}, {"model": "cb-gemini-flash-high", "provider": "custom", "requested_provider": "ai-router"}),
    ],
    ids=["session_model_turn2", "request_model_override", "session_override_model_only", "session_override_rehydrated"],
)
def test_named_custom_default_provider_never_leaks_to_openrouter_across_turns(
    tmp_path, monkeypatch, kwargs_extra, override
):
    """ISS-26: multi-turn session_model, request-model override, and session /model overrides on a
    named custom provider (ai-router) must keep requested_provider='ai-router' and its LAN base_url,
    never degrading to bare 'custom' or leaking OPENROUTER_API_KEY to openrouter.ai."""
    _configure_ai_router_home(tmp_path, monkeypatch)
    captured: dict[str, Any] = {}

    class FakeAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.provider = "custom"
            self.model = kwargs.get("model")

    monkeypatch.setattr("run_agent.AIAgent", FakeAgent)
    monkeypatch.setattr("gateway.run.GatewayRunner._load_reasoning_config", staticmethod(lambda model="": {}))
    monkeypatch.setattr("gateway.run.GatewayRunner._load_fallback_model", staticmethod(lambda: None))
    monkeypatch.setattr("tools.toolsets._get_platform_tools", lambda *_: set())
    adapter = _make_routing_adapter({})
    monkeypatch.setattr(adapter, "_ensure_store", lambda: None)
    monkeypatch.setattr(adapter, "_session_model_override_for", lambda *_: override)

    adapter._create_agent(session_id="iss26-session", **kwargs_extra)

    assert captured["model"] == "cb-gemini-flash-high"
    assert captured["base_url"] == "http://192.168.100.110:20128/v1"
    assert "openrouter.ai" not in str(captured["base_url"])
    assert captured["api_key"] == "sk-ai-router-local"
    assert captured["api_key"] != "sk-or-v1-leaked-secret"
    assert captured["provider"] == "custom"
    assert captured["requested_provider"] == "ai-router"


def test_prepare_api_runtime_preserves_named_custom_provider_on_turn2(tmp_path, monkeypatch):
    """ISS-26 sibling path: session_authority's prepare_api_runtime also calls _select_agent_runtime."""
    from gateway.run import _resolve_runtime_agent_kwargs
    from gateway.session_api_turn import api_execution, prepare_api_runtime

    _configure_ai_router_home(tmp_path, monkeypatch)
    adapter = _make_routing_adapter({})
    monkeypatch.setattr(adapter, "_session_model_override_for", lambda *_: None)
    runtime_kwargs = _resolve_runtime_agent_kwargs()
    token = api_execution.set({
        "adapter": adapter,
        "settings": {"session_model": "cb-gemini-flash-high", "confirmed_runtime_lock": False},
    })
    try:
        model, resolved = prepare_api_runtime("cb-gemini-flash-default", runtime_kwargs)
    finally:
        api_execution.reset(token)

    assert model == "cb-gemini-flash-high"
    assert resolved["base_url"] == "http://192.168.100.110:20128/v1"
    assert resolved["api_key"] == "sk-ai-router-local"
    assert resolved["requested_provider"] == "ai-router"


def test_switching_away_from_named_custom_default_clears_stale_requested_provider(tmp_path, monkeypatch):
    """Negative-impact guard: an in-memory /model override without a requested_provider key must not
    inherit the default named custom provider's requested_provider identity."""
    _configure_ai_router_home(tmp_path, monkeypatch)
    captured: dict[str, Any] = {}

    class FakeAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.provider = kwargs.get("provider", "")
            self.model = kwargs.get("model", "")

    monkeypatch.setattr("run_agent.AIAgent", FakeAgent)
    monkeypatch.setattr("gateway.run.GatewayRunner._load_reasoning_config", staticmethod(lambda model="": {}))
    monkeypatch.setattr("gateway.run.GatewayRunner._load_fallback_model", staticmethod(lambda: None))
    monkeypatch.setattr("tools.toolsets._get_platform_tools", lambda *_: set())
    adapter = _make_routing_adapter({})
    monkeypatch.setattr(adapter, "_ensure_store", lambda: None)
    monkeypatch.setattr(adapter, "_session_model_override_for", lambda *_: {
        "model": "override-model",
        "provider": "sessionprov",
        "api_key": "sk-session-only",
        "base_url": "http://127.0.0.1:19001/v1",
    })

    adapter._create_agent(session_id="switch-away")

    assert captured["model"] == "override-model"
    assert captured["provider"] == "sessionprov"
    assert captured["requested_provider"] == "sessionprov"
    assert captured["api_key"] == "sk-session-only"

    # Also verify pre-populated runtime_kwargs (where requested_provider="ai-router" was already set)
    # clears the stale requested_provider when an unresolvable route switches provider via line 2153.
    from gateway.run import _resolve_runtime_agent_kwargs
    prepopulated = _resolve_runtime_agent_kwargs()
    assert prepopulated["requested_provider"] == "ai-router"
    monkeypatch.setattr(adapter, "_session_model_override_for", lambda *_: None)
    adapter._select_agent_runtime(
        prepopulated,
        "cb-gemini-flash-default",
        requested_model=None,
        requested_provider=None,
        route={"model": "route-model", "provider": "routeprov", "api_key": "sk-r", "base_url": "http://127.0.0.1:19002/v1"},
        session_model=None,
        confirmed_runtime_lock=False,
        gateway_session_key=None,
        session_id="switch-route",
    )
    assert prepopulated["provider"] == "routeprov"
    assert prepopulated["requested_provider"] == "routeprov"


def test_confirmed_lock_on_named_custom_provider_keeps_lock_parity(tmp_path, monkeypatch):
    """Negative-impact guard: confirmed_runtime_lock on ai-router keeps provider='custom' for runtime
    lock verification while preserving requested_provider='ai-router'."""
    _configure_ai_router_home(tmp_path, monkeypatch)
    captured: dict[str, Any] = {}

    class FakeAgent:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.provider = "custom"
            self.model = kwargs.get("model", "")

    monkeypatch.setattr("run_agent.AIAgent", FakeAgent)
    monkeypatch.setattr("gateway.run.GatewayRunner._load_reasoning_config", staticmethod(lambda model="": {}))
    monkeypatch.setattr("gateway.run.GatewayRunner._load_fallback_model", staticmethod(lambda: None))
    monkeypatch.setattr("tools.toolsets._get_platform_tools", lambda *_: set())
    adapter = _make_routing_adapter({})
    monkeypatch.setattr(adapter, "_ensure_store", lambda: None)
    monkeypatch.setattr(adapter, "_session_model_override_for", lambda *_: None)

    agent = adapter._create_agent(
        session_id="locked-ai-router",
        requested_provider="ai-router",
        requested_model="cb-gemini-flash-high",
        confirmed_runtime_lock=True,
    )
    meta = adapter._turn_runtime_metadata(
        agent,
        route={"provider": "ai-router", "model": "cb-gemini-flash-high"},
        requested_runtime={"provider": "ai-router", "model": "cb-gemini-flash-high"},
        route_source="session_model_lock",
        confirmed_runtime_lock=True,
    )

    assert captured["provider"] == "custom"
    assert captured["requested_provider"] == "ai-router"
    assert captured["base_url"] == "http://192.168.100.110:20128/v1"
    assert meta["provider"] == "custom"
    assert meta["requested"] == {"provider": "ai-router", "model": "cb-gemini-flash-high"}


@pytest.mark.asyncio
async def test_session_chat_http_e2e_turn2_preserves_ai_router_against_openrouter_env(tmp_path, monkeypatch):
    """End-to-end HTTP regression for ISS-26: POST /api/sessions -> Turn 1 & Turn 2 POST
    /api/sessions/{id}/chat with real SessionDB and real AIAgent initialization must keep
    ai-router's LAN endpoint and key on Turn 2 when session_model='cb-gemini-flash-high'."""
    from aiohttp.test_utils import TestClient, TestServer
    from run_agent import AIAgent
    from tests.gateway.test_api_server import _create_app, _make_adapter

    _configure_ai_router_home(tmp_path, monkeypatch)
    seen_turns: list[dict[str, Any]] = []

    def fake_run_conversation(self, user_message: str, **kwargs):
        seen_turns.append({
            "user_message": user_message,
            "model": self.model,
            "provider": self.provider,
            "requested_provider": self.requested_provider,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "client_base_url": str(getattr(self.client, "base_url", "")),
            "client_api_key": getattr(self.client, "api_key", ""),
        })
        return {"final_response": f"ack:{user_message}", "messages": [], "api_calls": 1}

    monkeypatch.setattr(AIAgent, "run_conversation", fake_run_conversation)
    monkeypatch.setattr("tools.toolsets._get_platform_tools", lambda *_: set())
    adapter = _make_adapter(api_key="sk-http-auth")
    app = _create_app(adapter)
    app.router.add_post("/api/sessions", adapter._handle_create_session)
    headers = {"Authorization": "Bearer sk-http-auth"}

    try:
        async with TestClient(TestServer(app)) as cli:
            created = await cli.post("/api/sessions", json={"model": "cb-gemini-flash-high"}, headers=headers)
            assert created.status == 201
            session_id = (await created.json())["session"]["id"]

            for turn_idx in (1, 2):
                resp = await cli.post(
                    f"/api/sessions/{session_id}/chat",
                    json={"message": f"turn-{turn_idx}"},
                    headers=headers,
                )
                assert resp.status == 200
                payload = await resp.json()
                assert f"ack:turn-{turn_idx}" in json.dumps(payload)
    finally:
        adapter._memory_sessions.close_all()
        if getattr(adapter, "_session_db", None) is not None:
            close_fn = getattr(adapter._session_db, "close", None)
            if callable(close_fn):
                close_fn()

    assert len(seen_turns) == 2
    for turn in seen_turns:
        assert turn["model"] == "cb-gemini-flash-high"
        assert turn["provider"] == "custom"
        assert turn["requested_provider"] == "ai-router"
        assert turn["base_url"] == "http://192.168.100.110:20128/v1"
        assert "openrouter.ai" not in turn["client_base_url"]
        assert "192.168.100.110:20128" in turn["client_base_url"]
        assert turn["api_key"] == "sk-ai-router-local"
        assert turn["client_api_key"] == "sk-ai-router-local"


@pytest.mark.parametrize("selection", ["request", "lock", "route", "override"])
def test_selected_provider_auth_failure_never_uses_default(monkeypatch, selection):
    from types import SimpleNamespace

    _patch_create_agent_runtime(monkeypatch, {}, lambda **kwargs: SimpleNamespace())
    adapter = _make_routing_adapter({})
    monkeypatch.setattr(adapter, "_ensure_store", lambda: None)
    override = {"provider": "custom:selected", "model": "selected-model"} if selection == "override" else None
    monkeypatch.setattr(adapter, "_session_model_override_for", lambda *_: override)

    def unavailable_selected(*args, **kwargs):
        raise RuntimeError("selected credentials unavailable")

    monkeypatch.setattr("gateway.platforms.api_server._resolve_request_runtime_agent_kwargs", unavailable_selected)
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", unavailable_selected)
    kwargs: dict[str, Any] = {"session_id": "selected-session"}
    if selection in {"request", "lock"}:
        kwargs.update(requested_provider="custom:selected", requested_model="selected-model",
                      confirmed_runtime_lock=selection == "lock")
    elif selection == "route":
        kwargs["route"] = {"provider": "custom:selected", "model": "selected-model"}

    with pytest.raises(_ProviderAuthResolutionError, match="selected credentials unavailable"):
        adapter._create_agent(**kwargs)
