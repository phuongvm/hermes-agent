"""Regression tests for honcho_profile schema hardening and write/peer guards."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from plugins.memory.honcho import HonchoMemoryProvider
from plugins.memory.honcho.tool_schemas import PROFILE_SCHEMA, _PEER


def _make_provider(*, is_bot: bool = False) -> HonchoMemoryProvider:
    provider = HonchoMemoryProvider()
    provider._session_key = "agent:main:test"
    provider._session_initialized = True
    provider._cron_skipped = False
    provider._manager = MagicMock()
    provider._manager.get_peer_card.return_value = ["existing fact"]
    provider._manager.set_peer_card.side_effect = lambda _sk, card, peer="user": list(card)
    provider._config = SimpleNamespace(
        user_observe_me=True,
        user_observe_others=True,
        ai_observe_me=True,
        ai_observe_others=True,
        message_max_chars=25000,
        a2a_sessions=True,
    )
    provider._dialectic_cadence = 1
    provider._turn_count = 5
    if is_bot:
        provider._turn_author = {"id": "bot:coder", "name": "coder", "is_bot": True}
    return provider


class TestProfileSchemaHardening:
    def test_peer_max_length_is_128(self):
        assert _PEER.get("maxLength") == 128
        assert PROFILE_SCHEMA["parameters"]["properties"]["peer"].get("maxLength") == 128

    def test_profile_schema_sets_strict_false_and_optional_action_enum(self):
        assert PROFILE_SCHEMA.get("strict") is False
        props = PROFILE_SCHEMA["parameters"]["properties"]
        assert props["action"]["type"] == "string"
        assert props["action"]["enum"] == ["get", "set"]
        assert "action" not in PROFILE_SCHEMA["parameters"]["required"]


class TestProfileToolGuards:
    @pytest.mark.parametrize(
        "args,expected_peer",
        [
            ({}, "user"),
            ({"action": ""}, "user"),
            ({"action": "get"}, "user"),
            ({"action": "get", "card": []}, "user"),
            ({"peer": "   "}, "user"),
            ({"peer": "  alice  ", "action": "get"}, "alice"),
            ({"peer": "p" * 128}, "p" * 128),
        ],
    )
    def test_read_paths_normalize_peer_and_never_write(self, args, expected_peer):
        provider = _make_provider()
        payload = json.loads(provider.handle_tool_call("honcho_profile", args))
        assert payload == {"result": ["existing fact"]}
        provider._manager.get_peer_card.assert_called_once_with("agent:main:test", peer=expected_peer)
        provider._manager.set_peer_card.assert_not_called()

    @pytest.mark.parametrize(
        "args",
        [
            {"card": ["accidental overwrite"]},
            {"action": "", "card": ["accidental overwrite"]},
            {"action": "get", "card": ["accidental overwrite"]},
        ],
    )
    def test_non_empty_card_without_action_set_is_refused(self, args):
        provider = _make_provider()
        payload = json.loads(provider.handle_tool_call("honcho_profile", args))
        assert "error" in payload
        provider._manager.set_peer_card.assert_not_called()
        provider._manager.get_peer_card.assert_not_called()

    @pytest.mark.parametrize(
        "args",
        [
            {"action": "set"},
            {"action": "set", "card": None},
            {"action": "set", "card": []},
        ],
    )
    def test_action_set_without_non_empty_card_is_refused(self, args):
        provider = _make_provider()
        payload = json.loads(provider.handle_tool_call("honcho_profile", args))
        assert "error" in payload
        provider._manager.set_peer_card.assert_not_called()
        provider._manager.get_peer_card.assert_not_called()

    def test_action_set_with_card_writes_normalized_peer(self):
        provider = _make_provider()
        payload = json.loads(
            provider.handle_tool_call(
                "honcho_profile",
                {"action": "set", "peer": "  alice  ", "card": ["Fact 1", "Fact 2"]},
            )
        )
        assert payload == {"result": "Peer card updated (2 facts).", "card": ["Fact 1", "Fact 2"]}
        provider._manager.set_peer_card.assert_called_once_with(
            "agent:main:test", ["Fact 1", "Fact 2"], peer="alice"
        )

    @pytest.mark.parametrize(
        "args",
        [
            {"peer": "x" * 129},
            {"action": "get", "peer": "x" * 200},
            {"action": "set", "peer": "x" * 129, "card": ["Fact 1"]},
        ],
    )
    def test_peer_longer_than_128_chars_is_rejected(self, args):
        provider = _make_provider()
        payload = json.loads(provider.handle_tool_call("honcho_profile", args))
        assert "error" in payload
        provider._manager.get_peer_card.assert_not_called()
        provider._manager.set_peer_card.assert_not_called()

    @pytest.mark.parametrize(
        "args",
        [
            {"action": "delete"},
            {"action": "write", "card": ["Fact 1"]},
            {"action": 123},
        ],
    )
    def test_invalid_action_is_rejected(self, args):
        provider = _make_provider()
        payload = json.loads(provider.handle_tool_call("honcho_profile", args))
        assert "error" in payload
        provider._manager.get_peer_card.assert_not_called()
        provider._manager.set_peer_card.assert_not_called()

    @pytest.mark.parametrize(
        "args",
        [
            {"card": ["Fact 1"]},
            {"action": "set"},
            {"action": "set", "card": ["Fact 1"]},
        ],
    )
    def test_bot_turn_refusal_fires_first_on_write_intent(self, args):
        provider = _make_provider(is_bot=True)
        payload = json.loads(provider.handle_tool_call("honcho_profile", args))
        assert "error" in payload
        assert "bot-to-bot turn" in payload["error"]
        provider._manager.set_peer_card.assert_not_called()
        provider._manager.get_peer_card.assert_not_called()
