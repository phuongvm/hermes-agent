"""Tests for plugins/memory/honcho/client.py — Honcho client configuration."""

import importlib.util
import json
import os
import sys
import types
from pathlib import Path
from unittest.mock import patch, MagicMock

from hermes_cli.profiles import _get_default_hermes_home

import pytest

from plugins.memory.honcho.client import (
    HonchoClientConfig,
    get_honcho_client,
    profile_host_key,
    reset_honcho_client,
    resolve_active_host,
    resolve_config_path,
)




class TestFromEnv:
    def test_reads_api_key_from_env(self):
        with patch.dict(os.environ, {"HONCHO_API_KEY": "test-key-123"}):
            config = HonchoClientConfig.from_env()
        assert config.api_key == "test-key-123"
        assert config.enabled is True




    def test_enabled_without_api_key_when_base_url_set(self):
        """base_url alone (no API key) is sufficient to enable a local instance."""
        with patch.dict(os.environ, {"HONCHO_BASE_URL": "http://localhost:8000"}, clear=False):
            os.environ.pop("HONCHO_API_KEY", None)
            config = HonchoClientConfig.from_env()
        assert config.api_key is None
        assert config.base_url == "http://localhost:8000"
        assert config.enabled is True


    def test_honcho_url_env_var_is_honored(self):
        """HONCHO_URL is the SDK's own env var; from_env() accepts it too."""
        with patch.dict(os.environ, {"HONCHO_URL": "http://localhost:8000"}, clear=False):
            os.environ.pop("HONCHO_API_KEY", None)
            os.environ.pop("HONCHO_BASE_URL", None)
            config = HonchoClientConfig.from_env()
        assert config.base_url == "http://localhost:8000"
        assert config.enabled is True


    def test_honcho_base_url_wins_over_honcho_url(self):
        with patch.dict(
            os.environ,
            {
                "HONCHO_BASE_URL": "http://localhost:8000",
                "HONCHO_URL": "http://localhost:9999",
            },
            clear=False,
        ):
            config = HonchoClientConfig.from_env()
        assert config.base_url == "http://localhost:8000"


class TestFromGlobalConfig:
    def test_missing_config_falls_back_to_env(self, tmp_path):
        with patch.dict(os.environ, {}, clear=True):
            config = HonchoClientConfig.from_global_config(
                config_path=tmp_path / "nonexistent.json"
            )
        # Should fall back to from_env
        assert config.enabled is False
        assert config.api_key is None


    def test_missing_config_still_reads_honcho_url(self, tmp_path):
        """The env fallback path must honor HONCHO_URL, not just HONCHO_BASE_URL.

        from_global_config() returns from_env() when the config file is
        absent, so a fallback that only from_global_config() understood
        would silently do nothing for users with no ~/.honcho/config.json.
        """
        with patch.dict(os.environ, {"HONCHO_URL": "http://localhost:8000"}, clear=True):
            config = HonchoClientConfig.from_global_config(
                config_path=tmp_path / "nonexistent.json"
            )
        assert config.base_url == "http://localhost:8000"
        assert config.enabled is True


    def test_base_url_from_sdk_native_endpoint_block(self, tmp_path):
        """endpoint.baseUrl is the SDK-native spelling Claude Desktop writes."""
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({
            "apiKey": "key",
            "endpoint": {"baseUrl": "http://localhost:8000"},
        }))

        with patch.dict(os.environ, {}, clear=True):
            config = HonchoClientConfig.from_global_config(config_path=config_file)
        assert config.base_url == "http://localhost:8000"


    def test_endpoint_base_url_wins_over_top_level_and_env(self, tmp_path):
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({
            "endpoint": {"baseUrl": "http://localhost:8000"},
            "baseUrl": "http://localhost:9001",
            "base_url": "http://localhost:9002",
        }))

        with patch.dict(os.environ, {"HONCHO_BASE_URL": "http://localhost:9003"}, clear=True):
            config = HonchoClientConfig.from_global_config(config_path=config_file)
        assert config.base_url == "http://localhost:8000"


    def test_endpoint_block_non_dict_is_ignored(self, tmp_path):
        """A malformed endpoint value falls through instead of crashing."""
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({
            "endpoint": "http://localhost:8000",
            "baseUrl": "http://localhost:9001",
        }))

        with patch.dict(os.environ, {}, clear=True):
            config = HonchoClientConfig.from_global_config(config_path=config_file)
        assert config.base_url == "http://localhost:9001"


    def test_host_block_overrides_root(self, tmp_path):
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({
            "apiKey": "key",
            "workspace": "root-ws",
            "aiPeer": "root-ai",
            "hosts": {
                "hermes": {
                    "workspace": "host-ws",
                    "aiPeer": "host-ai",
                }
            }
        }))

        config = HonchoClientConfig.from_global_config(config_path=config_file)
        assert config.workspace_id == "host-ws"
        assert config.ai_peer == "host-ai"


    def test_context_tokens_explicit_sets_cap(self, tmp_path):
        """Explicit contextTokens in config sets the cap."""
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({"apiKey": "***", "contextTokens": 1200}))
        config = HonchoClientConfig.from_global_config(config_path=config_file)
        assert config.context_tokens == 1200


    def test_recall_mode_from_config(self, tmp_path):
        """recallMode is read from config, host block wins."""
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({
            "apiKey": "key",
            "recallMode": "tools",
            "hosts": {"hermes": {"recallMode": "context"}},
        }))
        config = HonchoClientConfig.from_global_config(config_path=config_file)
        assert config.recall_mode == "context"


    def test_corrupt_config_falls_back_to_env(self, tmp_path):
        config_file = tmp_path / "config.json"
        config_file.write_text("not valid json{{{")

        config = HonchoClientConfig.from_global_config(config_path=config_file)
        # Should fall back to from_env without crashing
        assert isinstance(config, HonchoClientConfig)

    def test_base_url_host_block_overrides_root_and_env(self, tmp_path):
        """Host-specific baseUrl should win for self-hosted Honcho deployments."""
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({
            "baseUrl": "http://root:9000",
            "hosts": {"hermes": {"baseUrl": "http://host-block:9001"}},
        }))

        with patch.dict(os.environ, {"HONCHO_BASE_URL": "http://env:8000"}, clear=False):
            config = HonchoClientConfig.from_global_config(config_path=config_file)
        assert config.base_url == "http://host-block:9001"

    def test_base_url_full_precedence_chain(self, tmp_path):
        """Invariant: host block > endpoint.baseUrl (SDK-native) > flat root
        > HONCHO_BASE_URL > HONCHO_URL. Pins the composed order of #14489
        (host block) and #43803 (endpoint block + HONCHO_URL)."""
        config_file = tmp_path / "config.json"
        layers = {
            "hosts": {"hermes": {"baseUrl": "http://host:1"}},
            "endpoint": {"baseUrl": "http://endpoint:2"},
            "baseUrl": "http://flat:3",
        }
        env = {"HONCHO_BASE_URL": "http://envbase:4", "HONCHO_URL": "http://envurl:5"}
        expected = [
            "http://host:1",     # full stack -> host block wins
            "http://endpoint:2", # drop host block -> SDK-native endpoint
            "http://flat:3",     # drop endpoint -> flat root key
            "http://envbase:4",  # empty file -> HONCHO_BASE_URL
            "http://envurl:5",   # drop HONCHO_BASE_URL -> HONCHO_URL
        ]

        for i, want in enumerate(expected):
            cfg_dict = dict(layers)
            if i >= 1:
                cfg_dict.pop("hosts")
            if i >= 2:
                cfg_dict.pop("endpoint")
            if i >= 3:
                cfg_dict.pop("baseUrl")
            env_dict = dict(env)
            if i >= 4:
                env_dict.pop("HONCHO_BASE_URL")
            config_file.write_text(json.dumps(cfg_dict))
            with patch.dict(os.environ, env_dict, clear=True):
                config = HonchoClientConfig.from_global_config(config_path=config_file)
            assert config.base_url == want, f"layer {i}: got {config.base_url!r}, want {want!r}"


class TestResolveSessionName:
    def test_manual_override(self):
        config = HonchoClientConfig(sessions={"/home/user/proj": "custom-session"})
        assert config.resolve_session_name("/home/user/proj") == "custom-session"

    def test_derive_from_dirname(self):
        config = HonchoClientConfig()
        result = config.resolve_session_name("/home/user/my-project")
        assert result == "my-project"


    def test_per_repo_uses_git_root(self):
        config = HonchoClientConfig(session_strategy="per-repo")
        with patch.object(
            HonchoClientConfig, "_git_repo_name", return_value="hermes-agent"
        ):
            result = config.resolve_session_name("/home/user/hermes-agent/subdir")
        assert result == "hermes-agent"


class TestResolveConfigPath:
    def test_prefers_hermes_home_when_exists(self, tmp_path):
        hermes_home = tmp_path / "hermes"
        hermes_home.mkdir()
        local_cfg = hermes_home / "honcho.json"
        local_cfg.write_text('{"apiKey": "local"}')

        with patch.dict(os.environ, {"HERMES_HOME": str(hermes_home)}):
            result = resolve_config_path()
        assert result == local_cfg

    def test_falls_back_to_default_profile_when_no_local(self, tmp_path, monkeypatch):
        # Profile mode: HERMES_HOME points at ~/.hermes/profiles/<name>, so
        # _get_default_hermes_home() must resolve back to ~/.hermes — that's
        # the bug the HOME-anchored helper fixes (vs. blindly using Path.home()).
        fake_home = tmp_path / "fakehome"
        fake_home.mkdir()
        default_home = fake_home / ".hermes"
        profile_home = default_home / "profiles" / "work"
        profile_home.mkdir(parents=True)
        default_cfg = default_home / "honcho.json"
        default_cfg.write_text('{"apiKey": "default-key"}')

        monkeypatch.setattr(Path, "home", lambda: fake_home)
        monkeypatch.setenv("HERMES_HOME", str(profile_home))

        result = resolve_config_path()

        assert _get_default_hermes_home() == default_home
        assert result == default_cfg


class TestResolveActiveHost:
    def test_profile_host_key_uses_honcho_safe_separator(self):
        assert profile_host_key("coder") == "hermes_coder"
        assert profile_host_key("default") == "hermes"


    def test_explicit_env_var_wins(self):
        with patch.dict(os.environ, {"HERMES_HONCHO_HOST": "hermes.coder"}):
            assert resolve_active_host() == "hermes.coder"

    def test_unscoped_multiplex_read_falls_back_to_profile_host(self, monkeypatch):
        """Under multiplex with no secret scope bound, the HERMES_HONCHO_HOST read raises
        UnscopedSecretError; resolution must fall back to the active profile's host key and
        never borrow the process environ (another profile's value)."""
        from agent import secret_scope

        monkeypatch.setenv("HERMES_HONCHO_HOST", "leaked-from-environ")
        monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "coder")
        was_active = secret_scope.is_multiplex_active()
        secret_scope.set_multiplex_active(True)
        try:
            with pytest.raises(secret_scope.UnscopedSecretError):
                secret_scope.get_secret("HERMES_HONCHO_HOST", "")
            assert resolve_active_host() == "hermes_coder"
        finally:
            secret_scope.set_multiplex_active(was_active)




class TestProfileScopedConfig:
    def test_from_env_uses_profile_host(self):
        with patch.dict(os.environ, {"HONCHO_API_KEY": "key"}):
            config = HonchoClientConfig.from_env(host="hermes_coder")
        assert config.host == "hermes_coder"
        assert config.workspace_id == "hermes"  # shared workspace
        assert config.ai_peer == "hermes_coder"


class TestObservationModeMigration:
    """Existing configs without explicit observationMode keep 'unified' default."""

    def test_existing_config_defaults_to_unified(self, tmp_path):
        """Config with host block but no observationMode → 'unified' (old default)."""
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps({
            "apiKey": "k",
            "hosts": {"hermes": {"enabled": True, "aiPeer": "hermes"}},
        }))
        cfg = HonchoClientConfig.from_global_config(config_path=cfg_file)
        assert cfg.observation_mode == "unified"



    def test_granular_observation_overrides_preset(self, tmp_path):
        """Explicit observation object overrides both preset and migration default."""
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps({
            "apiKey": "k",
            "hosts": {"hermes": {
                "enabled": True,
                "observation": {
                    "user": {"observeMe": True, "observeOthers": False},
                    "ai": {"observeMe": False, "observeOthers": True},
                },
            }},
        }))
        cfg = HonchoClientConfig.from_global_config(config_path=cfg_file)
        # observation_mode falls back to "unified" (migration), but
        # granular booleans from the observation object win
        assert cfg.user_observe_me is True
        assert cfg.user_observe_others is False
        assert cfg.ai_observe_me is False
        assert cfg.ai_observe_others is True


class TestGetHonchoClient:
    def teardown_method(self):
        reset_honcho_client()

    @pytest.mark.skipif(
        not importlib.util.find_spec("honcho"),
        reason="honcho SDK not installed"
    )
    def test_dot_form_legacy_host_key_keeps_local_api_key(self):
        """Regression for #37436: a legacy dot-form host block (hermes.work)
        must be found by the local-auth check. Before the _host_block fallback,
        the direct dict lookup missed it, the stored apiKey was dropped for the
        'local' placeholder, and every write 401'd silently."""
        fake_honcho = MagicMock(name="Honcho")
        cfg = HonchoClientConfig(
            api_key="explicit-local-key",
            base_url="http://localhost:8000",
            host="hermes_work",
            workspace_id="hermes",
            raw={"hosts": {"hermes.work": {"apiKey": "explicit-local-key"}}},
        )

        with patch("honcho.Honcho", return_value=fake_honcho) as mock_honcho:
            get_honcho_client(cfg)

        assert mock_honcho.call_args.kwargs["api_key"] == "explicit-local-key"

    @pytest.mark.skipif(
        not importlib.util.find_spec("honcho"),
        reason="honcho SDK not installed"
    )
    def test_local_base_url_without_host_key_uses_placeholder(self):
        """Without an explicit apiKey anywhere in honcho.json, a local
        base_url gets the SDK's non-empty placeholder instead of the (likely
        cloud, env-sourced) resolved key."""
        fake_honcho = MagicMock(name="Honcho")
        cfg = HonchoClientConfig(
            api_key="cloud-root-key",
            base_url="http://localhost:8000",
            host="hermes",
            workspace_id="hermes",
            raw={},
        )

        with patch("honcho.Honcho", return_value=fake_honcho) as mock_honcho:
            get_honcho_client(cfg)

        assert mock_honcho.call_args.kwargs["api_key"] == "local"

    @pytest.mark.skipif(
        not importlib.util.find_spec("honcho"),
        reason="honcho SDK not installed"
    )
    def test_local_base_url_honors_top_level_api_key(self):
        """Regression for #36098 issue 2: a top-level apiKey in honcho.json is
        explicit user intent and must be honored for local base_urls (AUTH_USE_AUTH
        self-hosts). Previously only a host-block apiKey escaped the 'local'
        placeholder, so the top-level key was dropped and every request 401'd."""
        fake_honcho = MagicMock(name="Honcho")
        cfg = HonchoClientConfig(
            api_key="explicit-top-level-key",
            base_url="http://localhost:8000",
            host="hermes",
            workspace_id="hermes",
            raw={"apiKey": "explicit-top-level-key"},
        )

        with patch("honcho.Honcho", return_value=fake_honcho) as mock_honcho:
            get_honcho_client(cfg)

        assert mock_honcho.call_args.kwargs["api_key"] == "explicit-top-level-key"




    @pytest.mark.skipif(
        not importlib.util.find_spec("honcho"),
        reason="honcho SDK not installed"
    )
    def test_managed_config_timeout_does_not_thrash_singleton(self, tmp_path, monkeypatch):
        """A managed-scope honcho.timeout with no user config.yaml must be seen
        by the staleness check (stable reuse), and a managed edit must trigger
        a rebuild. Regression for a memo that keyed only on the user file."""
        managed_dir = tmp_path / "managed"
        managed_dir.mkdir()
        managed_cfg = managed_dir / "config.yaml"
        managed_cfg.write_text("honcho:\n  timeout: 88\n")
        monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed_dir))

        fake_honcho_1 = MagicMock(name="Honcho_v1")
        fake_honcho_2 = MagicMock(name="Honcho_v2")
        cfg = HonchoClientConfig(
            api_key="test-key",
            workspace_id="hermes",
            environment="production",
        )

        with patch("honcho.Honcho", return_value=fake_honcho_1) as mock_h1:
            client1 = get_honcho_client(cfg)
            client2 = get_honcho_client(cfg)

        assert client1 is fake_honcho_1
        assert client2 is fake_honcho_1
        assert mock_h1.call_count == 1
        assert mock_h1.call_args.kwargs["timeout"] == 88.0

        # A managed-timeout edit is detected (same-size write, so bump mtime).
        managed_cfg.write_text("honcho:\n  timeout: 99\n")
        st = managed_cfg.stat()
        os.utime(managed_cfg, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        with patch("honcho.Honcho", return_value=fake_honcho_2) as mock_h2:
            client3 = get_honcho_client(cfg)

        assert client3 is fake_honcho_2
        mock_h2.assert_called_once()
        assert mock_h2.call_args.kwargs["timeout"] == 99.0


class TestResolveSessionNameGatewayKey:
    """Regression tests for gateway_session_key priority in resolve_session_name.

    Ensures gateway platforms get stable per-chat Honcho sessions even when
    sessionStrategy=per-session would otherwise create ephemeral sessions.
    Regression: plugin refactor 924bc67e dropped gateway key plumbing.
    """

    def test_gateway_key_overrides_per_session_strategy(self):
        """gateway_session_key must win over per-session session_id."""
        config = HonchoClientConfig(session_strategy="per-session")
        result = config.resolve_session_name(
            session_id="20260412_171002_69bb38",
            gateway_session_key="agent:main:telegram:dm:8439114563",
        )
        assert result == "agent-main-telegram-dm-8439114563"


    def test_gateway_key_sanitizes_special_chars(self):
        """Colons and other non-alphanumeric chars are replaced with hyphens."""
        config = HonchoClientConfig()
        result = config.resolve_session_name(
            gateway_session_key="agent:main:telegram:dm:8439114563",
        )
        assert result == "agent-main-telegram-dm-8439114563"
        assert ":" not in result


class TestResolveSessionNameLengthLimit:
    """Regression tests for Honcho's 100-char session ID limit (issue #13868).

    Long gateway session keys (Matrix room+event IDs, Telegram supergroup
    reply chains, Slack thread IDs with long workspace prefixes) can overflow
    Honcho's 100-char session_id limit after sanitization. Before this fix,
    every Honcho API call for those sessions 400'd with "session_id too long".
    """

    HONCHO_MAX = 100

    def test_short_gateway_key_unchanged(self):
        """Short keys must not get a hash suffix appended."""
        config = HonchoClientConfig()
        result = config.resolve_session_name(
            gateway_session_key="agent:main:telegram:dm:8439114563",
        )
        # Unchanged fast-path: sanitize only, no truncation, no hash suffix.
        assert result == "agent-main-telegram-dm-8439114563"
        assert len(result) <= self.HONCHO_MAX


    def test_long_gateway_key_truncated_to_limit(self):
        """An over-limit sanitized key must truncate to exactly 100 chars."""
        key = "!roomid:matrix.example.org|" + "$event_" + ("a" * 300)
        config = HonchoClientConfig()
        result = config.resolve_session_name(gateway_session_key=key)
        assert result is not None
        assert len(result) == self.HONCHO_MAX


    def test_distinct_long_keys_do_not_collide(self):
        """Two long keys sharing a prefix must produce different truncated IDs."""
        prefix = "matrix:!room:example.org|" + "a" * 200
        key_a = prefix + "-suffix-alpha"
        key_b = prefix + "-suffix-beta"
        config = HonchoClientConfig()
        result_a = config.resolve_session_name(gateway_session_key=key_a)
        result_b = config.resolve_session_name(gateway_session_key=key_b)
        assert result_a != result_b
        assert len(result_a) == self.HONCHO_MAX
        assert len(result_b) == self.HONCHO_MAX


class TestDialecticDepthParsing:
    """Tests for _parse_dialectic_depth and _parse_dialectic_depth_levels."""


    def test_depth_clamped_high(self, tmp_path):
        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({"apiKey": "***", "dialecticDepth": 10}))
        config = HonchoClientConfig.from_global_config(config_path=config_file)
        assert config.dialectic_depth == 3


class TestGetHonchoClientBaseUrlDoublePrefixFix:
    """Regression tests for #20688 — Honcho SDK double-prefixing of /v3 for
    self-hosted instances where base_url already contains a version path."""

    def teardown_method(self):
        reset_honcho_client()

    @pytest.mark.skipif(
        not importlib.util.find_spec("honcho"),
        reason="honcho SDK not installed"
    )
    def test_local_base_url_with_v3_suffix_stripped(self):
        """base_url 'http://localhost:38000/v3' must become 'http://localhost:38000'
        before passing to the Honcho SDK to avoid double '/v3/v3' prefixing."""
        fake_honcho = MagicMock(name="Honcho")
        cfg = HonchoClientConfig(
            api_key=None,
            base_url="http://localhost:38000/v3",
            workspace_id="hermes",
            environment="production",
        )

        with patch("honcho.Honcho", return_value=fake_honcho) as mock_honcho, \
             patch("hermes_cli.config.load_config", return_value={}):
            get_honcho_client(cfg)

        mock_honcho.assert_called_once()
        passed_base_url = mock_honcho.call_args.kwargs.get("base_url")
        assert passed_base_url == "http://localhost:38000", (
            f"Expected 'http://localhost:38000', got {passed_base_url!r}"
        )


    def test_lan_default_host_empty_key_uses_local_placeholder(self, tmp_path):
        """Regression for #61661: setup-style root baseUrl + defaultHost + LAN IP
        must not pass an empty/None api_key to the SDK for a no-auth local server."""
        config_file = tmp_path / "honcho.json"
        config_file.write_text(json.dumps({
            "defaultHost": "local",
            "baseUrl": "http://192.168.2.112:8000",
            "hosts": {
                "local": {
                    "workspace": "local-ws",
                    "aiPeer": "local-ai",
                    "apiKey": "",
                },
            },
        }))

        with patch.dict(os.environ, {}, clear=True), \
             patch("hermes_cli.profiles.get_active_profile_name", return_value="default"), \
             patch("plugins.memory.honcho.client.resolve_config_path", return_value=config_file):
            cfg = HonchoClientConfig.from_global_config(config_path=config_file)

        assert cfg.host == "local"
        assert cfg.workspace_id == "local-ws"
        assert cfg.ai_peer == "local-ai"
        assert cfg.api_key is None
        assert cfg.base_url == "http://192.168.2.112:8000"

        fake_honcho = MagicMock(name="Honcho")
        mock_honcho = MagicMock(return_value=fake_honcho)
        fake_honcho_module = types.SimpleNamespace(Honcho=mock_honcho)
        with patch.dict(sys.modules, {"honcho": fake_honcho_module}), \
             patch("hermes_cli.config.load_config", return_value={}):
            get_honcho_client(cfg)

        mock_honcho.assert_called_once()
        assert mock_honcho.call_args.kwargs["api_key"] == "local"
        assert mock_honcho.call_args.kwargs["base_url"] == "http://192.168.2.112:8000"


    @pytest.mark.skipif(
        not importlib.util.find_spec("honcho"),
        reason="honcho SDK not installed"
    )
    @pytest.mark.parametrize(
        "raw_url, expected",
        [
            # LAN IP self-host with trailing slash
            ("http://192.168.1.20:38000/v3/", "http://192.168.1.20:38000"),
            # custom domain, higher version segment
            ("https://honcho.lab.internal/v12", "https://honcho.lab.internal"),
            # self-host without a version segment is left unchanged
            ("https://honcho.my.ts.net", "https://honcho.my.ts.net"),
        ],
    )
    def test_self_hosted_base_url_version_stripped(self, raw_url, expected):
        """Non-loopback self-hosted instances (LAN IPs, Tailscale, custom
        domains) must get the same version-segment stripping as localhost.
        Regression for #20688 recurring on any non-loopback self-host."""
        fake_honcho = MagicMock(name="Honcho")
        cfg = HonchoClientConfig(
            api_key="self-host-key",
            base_url=raw_url,
            workspace_id="hermes",
            environment="production",
        )

        with patch("honcho.Honcho", return_value=fake_honcho) as mock_honcho, \
             patch("hermes_cli.config.load_config", return_value={}):
            get_honcho_client(cfg)

        mock_honcho.assert_called_once()
        passed_base_url = mock_honcho.call_args.kwargs.get("base_url")
        assert passed_base_url == expected, (
            f"Expected {expected!r}, got {passed_base_url!r}"
        )


def _make_jwt(header: object, payload: object, signature: str = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") -> str:
    import base64

    def _b64u(obj: object) -> str:
        raw = obj.encode("utf-8") if isinstance(obj, str) else json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{_b64u(header)}.{_b64u(payload)}.{signature}"


_SAMPLE_HS256_JWT = _make_jwt(
    {"alg": "HS256", "typ": "JWT"},
    {"w": "hermes_agent4070", "t": 1734000000},
)


class TestLooksLikeJwt:
    def test_looks_like_jwt_accepts_valid_three_segment_jwt(self):
        from plugins.memory.honcho.client import _looks_like_jwt

        assert _looks_like_jwt(_SAMPLE_HS256_JWT) is True
        # Valid base64url padding up to two '=' characters is also accepted.
        padded_jwt = _make_jwt({"alg": "RS256"}, {"sub": "u1"}, signature="c2lnbmF0dXJl==")
        # 'c2lnbmF0dXJl' has len 12 (mod 4 == 0), whereas 'c2lnbmF0dXI=' has len 12 with 1 '='.
        valid_padded_jwt = _make_jwt({"alg": "RS256"}, {"sub": "u1"}, signature="c2lnbmF0dXI=")
        assert _looks_like_jwt(padded_jwt) is False
        assert _looks_like_jwt(valid_padded_jwt) is True

    @pytest.mark.parametrize(
        "candidate",
        [
            None,
            123,
            "",
            f" {_SAMPLE_HS256_JWT}",
            f"{_SAMPLE_HS256_JWT}\n",
            "cloud-root-key",
            "hch-v3-secret",
            "hch-at-oauth-token",
            f"hch-{_SAMPLE_HS256_JWT}",
            "only.two",
            f"{_SAMPLE_HS256_JWT}.fourth",
            _make_jwt({"alg": "HS256"}, {"w": "ws"}, signature=""),
            _make_jwt({"alg": "HS256"}, {"w": "ws"}, signature="bad+slash/char"),
            _make_jwt({"alg": "none"}, {"w": "ws"}),
            _make_jwt({"alg": "NONE"}, {"w": "ws"}),
            _make_jwt({"alg": "   "}, {"w": "ws"}),
            _make_jwt({"typ": "JWT"}, {"w": "ws"}),
            _make_jwt(["not", "a", "dict"], {"w": "ws"}),
            _make_jwt({"alg": "HS256"}, ["not", "an", "object"]),
            _make_jwt("not-json-header", {"w": "ws"}),
            _make_jwt({"alg": "HS256"}, "not-json-payload"),
        ],
    )
    def test_looks_like_jwt_rejects_non_jwt_or_unsigned_candidates(self, candidate):
        from plugins.memory.honcho.client import _looks_like_jwt

        assert _looks_like_jwt(candidate) is False


class TestResolveEffectiveApiKey:
    def test_resolve_effective_api_key_base_url_prefers_config_then_yaml(self):
        from plugins.memory.honcho.client import resolve_effective_base_url

        cfg_explicit = HonchoClientConfig(base_url="http://192.168.100.110:8008")
        assert resolve_effective_base_url(
            cfg_explicit, honcho_cfg={"base_url": "http://localhost:9999"}
        ) == "http://192.168.100.110:8008"

        cfg_fallback = HonchoClientConfig(base_url=None)
        assert resolve_effective_base_url(
            cfg_fallback, honcho_cfg={"base_url": "http://192.168.100.110:8008"}
        ) == "http://192.168.100.110:8008"

        assert resolve_effective_base_url(cfg_fallback, honcho_cfg={}) is None

    def test_resolve_effective_api_key_explicit_empty_host_opts_out_of_ambient_jwt(self, monkeypatch):
        from plugins.memory.honcho.client import resolve_effective_api_key

        monkeypatch.setenv("HONCHO_LOCAL_AUTH", "1")
        cfg = HonchoClientConfig(
            host="hermes",
            api_key=_SAMPLE_HS256_JWT,
            base_url="http://192.168.2.112:8000",
            raw={
                "apiKey": "root-key",
                "useEnvApiKey": True,
                "hosts": {"hermes": {"apiKey": "   "}},
            },
        )
        assert resolve_effective_api_key(cfg, honcho_cfg={"use_env_api_key": True}) == (
            "local",
            "local_placeholder",
        )

    def test_resolve_effective_api_key_honcho_json_host_dot_form_and_root_precedence(self):
        from plugins.memory.honcho.client import resolve_effective_api_key

        cfg_host = HonchoClientConfig(
            host="hermes",
            api_key="host-secret",
            base_url="http://192.168.100.110:8008",
            raw={"hosts": {"hermes": {"apiKey": "host-secret"}}},
        )
        assert resolve_effective_api_key(cfg_host, honcho_cfg={}) == ("host-secret", "honcho_json")

        cfg_dot = HonchoClientConfig(
            host="hermes_work",
            api_key="dot-secret",
            base_url="http://localhost:8000",
            raw={"hosts": {"hermes.work": {"apiKey": "dot-secret"}}},
        )
        assert resolve_effective_api_key(cfg_dot, honcho_cfg={}) == ("dot-secret", "honcho_json")

        cfg_root = HonchoClientConfig(
            host="hermes",
            api_key="root-secret",
            base_url="http://localhost:8000",
            raw={"apiKey": "root-secret"},
        )
        assert resolve_effective_api_key(cfg_root, honcho_cfg={}) == ("root-secret", "honcho_json")

        # Named profile without apiKey does NOT inherit default hermes host apiKey.
        cfg_isolated = HonchoClientConfig(
            host="hermes_coder",
            api_key=None,
            base_url="http://192.168.100.110:8008",
            raw={"hosts": {"hermes": {"apiKey": "default-only"}, "hermes_coder": {"workspace": "ws"}}},
        )
        assert resolve_effective_api_key(cfg_isolated, honcho_cfg={}) == ("local", "local_placeholder")

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:8000",
            "http://192.168.100.110:8008",
            "http://100.64.0.5:8008",
        ],
    )
    def test_resolve_effective_api_key_local_and_lan_urls_honor_valid_env_jwt(self, url):
        from plugins.memory.honcho.client import resolve_effective_api_key

        cfg = HonchoClientConfig(
            host="hermes_coder",
            api_key=_SAMPLE_HS256_JWT,
            base_url=url,
            raw={"hosts": {"hermes_coder": {"workspace": "hermes_agent4070"}}},
        )
        assert resolve_effective_api_key(cfg, honcho_cfg={}) == (_SAMPLE_HS256_JWT, "env_jwt")

    @pytest.mark.parametrize("bad_key", ["cloud-root-key", "hch-v3-secret", "hch-at-token", None])
    def test_resolve_effective_api_key_local_urls_guard_against_cloud_and_opaque_env_keys(self, bad_key):
        from plugins.memory.honcho.client import resolve_effective_api_key

        cfg = HonchoClientConfig(
            host="hermes",
            api_key=bad_key,
            base_url="http://192.168.100.110:8008",
            raw={},
        )
        assert resolve_effective_api_key(cfg, honcho_cfg={}) == ("local", "local_placeholder")

    @pytest.mark.parametrize("flag_val", ["1", "true", "YES", "on"])
    def test_resolve_effective_api_key_explicit_opt_in_via_env_var(self, monkeypatch, flag_val):
        from plugins.memory.honcho.client import resolve_effective_api_key

        monkeypatch.setenv("HONCHO_LOCAL_AUTH", flag_val)
        cfg = HonchoClientConfig(
            host="hermes",
            api_key="opaque-self-host-token",
            base_url="http://192.168.100.110:8008",
            raw={},
        )
        assert resolve_effective_api_key(cfg, honcho_cfg={}) == ("opaque-self-host-token", "env_opt_in")

    def test_resolve_effective_api_key_explicit_opt_in_via_honcho_json_and_config_yaml(self, monkeypatch):
        from plugins.memory.honcho.client import resolve_effective_api_key

        monkeypatch.delenv("HONCHO_LOCAL_AUTH", raising=False)
        cfg_host_flag = HonchoClientConfig(
            host="hermes",
            api_key="opaque-host-opt-in",
            base_url="http://localhost:8000",
            raw={"hosts": {"hermes": {"useEnvApiKey": True}}},
        )
        assert resolve_effective_api_key(cfg_host_flag, honcho_cfg={}) == ("opaque-host-opt-in", "env_opt_in")

        cfg_root_flag = HonchoClientConfig(
            host="hermes",
            api_key="opaque-root-opt-in",
            base_url="http://localhost:8000",
            raw={"useEnvApiKey": True},
        )
        assert resolve_effective_api_key(cfg_root_flag, honcho_cfg={}) == ("opaque-root-opt-in", "env_opt_in")

        cfg_yaml_flag = HonchoClientConfig(
            host="hermes",
            api_key="opaque-yaml-opt-in",
            base_url="http://localhost:8000",
            raw={},
        )
        assert resolve_effective_api_key(cfg_yaml_flag, honcho_cfg={"use_env_api_key": True}) == (
            "opaque-yaml-opt-in",
            "env_opt_in",
        )

    def test_resolve_effective_api_key_unscoped_multiplex_honcho_local_auth_fails_closed(self, monkeypatch):
        from agent import secret_scope
        from plugins.memory.honcho.client import resolve_effective_api_key

        monkeypatch.setenv("HONCHO_LOCAL_AUTH", "1")
        cfg = HonchoClientConfig(
            host="hermes_coder",
            api_key="opaque-env-key",
            base_url="http://192.168.100.110:8008",
            raw={},
        )
        was_active = secret_scope.is_multiplex_active()
        secret_scope.set_multiplex_active(True)
        try:
            assert resolve_effective_api_key(cfg, honcho_cfg={}) == ("local", "local_placeholder")
        finally:
            secret_scope.set_multiplex_active(was_active)

    def test_resolve_effective_api_key_remote_urls_and_duck_typed_fake_config(self):
        from plugins.memory.honcho.client import resolve_effective_api_key

        cfg_remote = HonchoClientConfig(
            host="hermes",
            api_key="cloud-key",
            base_url="https://honcho-api.ptdev.vip",
            raw={},
        )
        assert resolve_effective_api_key(cfg_remote, honcho_cfg={}) == ("cloud-key", "env")

        cfg_none = HonchoClientConfig(host="hermes", api_key=None, base_url=None, raw={})
        assert resolve_effective_api_key(cfg_none, honcho_cfg={}) == (None, "none")

        # Duck-typed FakeConfig without .raw or .host attributes (Advisory 1).
        fake_cfg = types.SimpleNamespace(api_key="duck-key", base_url=None)
        assert resolve_effective_api_key(fake_cfg, honcho_cfg={}) == ("duck-key", "env")


class TestGetHonchoClientLanJwtWiring:
    def teardown_method(self):
        reset_honcho_client()

    def test_lan_base_url_forwards_vaultwarden_jwt(self):
        """G-01 regression: Vaultwarden-injected 3-segment JWT must reach Honcho SDK on LAN IP."""
        fake_honcho = MagicMock(name="Honcho")
        mock_honcho = MagicMock(return_value=fake_honcho)
        fake_honcho_module = types.SimpleNamespace(Honcho=mock_honcho)
        cfg = HonchoClientConfig(
            host="hermes_coder",
            workspace_id="hermes_agent4070",
            api_key=_SAMPLE_HS256_JWT,
            base_url="http://192.168.100.110:8008",
            raw={"hosts": {"hermes_coder": {"workspace": "hermes_agent4070"}}},
        )
        with patch.dict(sys.modules, {"honcho": fake_honcho_module}), \
             patch("hermes_cli.config.load_config", return_value={}):
            get_honcho_client(cfg)

        mock_honcho.assert_called_once()
        assert mock_honcho.call_args.kwargs["api_key"] == _SAMPLE_HS256_JWT
        assert mock_honcho.call_args.kwargs["base_url"] == "http://192.168.100.110:8008"

    def test_explicit_empty_host_api_key_beats_ambient_env_jwt(self, tmp_path):
        """An explicit empty host apiKey: '' must send 'local' even when HONCHO_API_KEY is a JWT."""
        config_file = tmp_path / "honcho.json"
        config_file.write_text(json.dumps({
            "baseUrl": "http://192.168.2.112:8000",
            "hosts": {"hermes": {"workspace": "local-ws", "apiKey": ""}},
        }))
        with patch.dict(os.environ, {"HONCHO_API_KEY": _SAMPLE_HS256_JWT}, clear=True):
            cfg = HonchoClientConfig.from_global_config(host="hermes", config_path=config_file)

        assert cfg.api_key == _SAMPLE_HS256_JWT
        fake_honcho = MagicMock(name="Honcho")
        mock_honcho = MagicMock(return_value=fake_honcho)
        fake_honcho_module = types.SimpleNamespace(Honcho=mock_honcho)
        with patch.dict(sys.modules, {"honcho": fake_honcho_module}), \
             patch("hermes_cli.config.load_config", return_value={}):
            get_honcho_client(cfg)

        mock_honcho.assert_called_once()
        assert mock_honcho.call_args.kwargs["api_key"] == "local"

    def test_config_yaml_base_url_forwards_jwt_and_strips_version(self):
        fake_honcho = MagicMock(name="Honcho")
        mock_honcho = MagicMock(return_value=fake_honcho)
        fake_honcho_module = types.SimpleNamespace(Honcho=mock_honcho)
        cfg = HonchoClientConfig(
            host="hermes",
            workspace_id="hermes_agent4070",
            api_key=_SAMPLE_HS256_JWT,
            base_url=None,
            raw={},
        )
        with patch.dict(sys.modules, {"honcho": fake_honcho_module}), \
             patch("hermes_cli.config.load_config", return_value={"honcho": {"base_url": "http://192.168.100.110:8008/v3"}}):
            get_honcho_client(cfg)

        mock_honcho.assert_called_once()
        assert mock_honcho.call_args.kwargs["api_key"] == _SAMPLE_HS256_JWT
        assert mock_honcho.call_args.kwargs["base_url"] == "http://192.168.100.110:8008"
