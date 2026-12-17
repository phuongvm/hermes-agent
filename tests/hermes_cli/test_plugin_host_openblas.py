"""PluginHost._env defaults OPENBLAS_NUM_THREADS=1 while preserving profile and operator overrides."""

from __future__ import annotations

import hermes_yaml as yaml

from hermes_cli import plugins as plugins_mod
from hermes_cli.plugin_isolation import is_launch_home
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tests.hermes_cli.plugin_host_support import _home_with_plugins


def _build_host_env(host) -> dict[str, str]:
    own = is_launch_home(host.home)
    launcher, templates = host._launcher(own)
    return host._env(own, templates, launcher)


def test_plugin_host_env_defaults_openblas_num_threads_to_one(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
    _home_with_plugins(tmp_path, monkeypatch, {})
    plugins_mod._reset_plugin_managers_for_tests()
    try:
        host = plugins_mod.get_plugin_manager()._plugin_host()
        env = _build_host_env(host)
        assert env.get("OPENBLAS_NUM_THREADS") == "1"
    finally:
        plugins_mod._reset_plugin_managers_for_tests()


def test_plugin_host_env_preserves_operator_and_profile_openblas_overrides(tmp_path, monkeypatch):
    # 1. Operator process-env override on the launch profile wins over the default "1".
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "8")
    launch_home = _home_with_plugins(tmp_path, monkeypatch, {})
    plugins_mod._reset_plugin_managers_for_tests()
    try:
        launch_host = plugins_mod.get_plugin_manager()._plugin_host()
        assert _build_host_env(launch_host).get("OPENBLAS_NUM_THREADS") == "8"

        # 2. Explicit profile .env override on the launch profile wins.
        monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
        (launch_home / ".env").write_text("OPENBLAS_NUM_THREADS=4\n", encoding="utf-8")
        assert _build_host_env(launch_host).get("OPENBLAS_NUM_THREADS") == "4"

        # 3. Routed non-launch profile .env override also survives served_profile_child_env scrubbing.
        routed_home = tmp_path / "routed-profile"
        routed_home.mkdir()
        (routed_home / "config.yaml").write_text(
            yaml.safe_dump({"plugins": {"isolation": "host"}}),
            encoding="utf-8",
        )
        (routed_home / ".env").write_text("OPENBLAS_NUM_THREADS=6\n", encoding="utf-8")
        token = set_hermes_home_override(routed_home)
        try:
            routed_host = plugins_mod.get_plugin_manager()._plugin_host()
            assert _build_host_env(routed_host).get("OPENBLAS_NUM_THREADS") == "6"
        finally:
            reset_hermes_home_override(token)

        # 4. Routed non-launch profile without override still gets default "1".
        routed_default = tmp_path / "routed-default"
        routed_default.mkdir()
        (routed_default / "config.yaml").write_text(
            yaml.safe_dump({"plugins": {"isolation": "host"}}),
            encoding="utf-8",
        )
        token2 = set_hermes_home_override(routed_default)
        try:
            routed_default_host = plugins_mod.get_plugin_manager()._plugin_host()
            assert _build_host_env(routed_default_host).get("OPENBLAS_NUM_THREADS") == "1"
        finally:
            reset_hermes_home_override(token2)
    finally:
        plugins_mod._reset_plugin_managers_for_tests()
