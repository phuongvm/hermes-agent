"""save_config fails closed on unapproved ``providers.<id>`` transport subkey loss."""
import inspect
from pathlib import Path

import pytest

from hermes_cli.config_backups import list_config_backups

_ORIGINAL = (
    "model:\n  default: cb-default\n  provider: ai-router\n"
    "providers:\n"
    "  ai-router:\n    name: AI Router\n    base_url: http://127.0.0.1:20128/v1\n"
    "    key_env: AI_ROUTER_API_KEY\n    api_type: openai\n    model: cb-default\n"
    "  spare:\n    base_url: http://127.0.0.1:9999/v1\n    key_env: SPARE_API_KEY\n"
)
_AI_ROUTER = {
    "name": "AI Router", "base_url": "http://127.0.0.1:20128/v1",
    "key_env": "AI_ROUTER_API_KEY", "api_type": "openai", "model": "cb-default",
}
_SPARE = {"base_url": "http://127.0.0.1:9999/v1", "key_env": "SPARE_API_KEY"}
_MODEL = {"default": "cb-default", "provider": "ai-router"}


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_ALLOW_PROVIDER_KEY_DROP", raising=False)
    (tmp_path / "config.yaml").write_text(_ORIGINAL)
    return tmp_path


def _reduced():
    return {"model": dict(_MODEL), "providers": {"ai-router": {"model": "cb-default"}, "spare": dict(_SPARE)}}


def test_error_type_and_signature():
    from hermes_cli.config import ProviderConfigLossError, save_config
    assert issubclass(ProviderConfigLossError, RuntimeError)
    param = inspect.signature(save_config).parameters["allow_provider_key_drop"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is False


def test_subkey_drop_raises_leaves_file_identical_and_snapshots(home: Path):
    from hermes_cli.config import ProviderConfigLossError, save_config
    cfg = home / "config.yaml"
    before = cfg.read_bytes()
    with pytest.raises(ProviderConfigLossError) as exc:
        save_config(_reduced())
    assert exc.value.lost_providers == {"ai-router": ["api_type", "base_url", "key_env", "name"]}
    msg = str(exc.value)
    assert "ai-router" in msg and "base_url" in msg and "key_env" in msg
    assert cfg.read_bytes() == before
    snaps = list_config_backups(cfg, "pre-shrink")
    assert len(snaps) == 1 and snaps[0].read_bytes() == before


def test_vanished_provider_block_raises(home: Path):
    from hermes_cli.config import ProviderConfigLossError, save_config
    before = (home / "config.yaml").read_bytes()
    with pytest.raises(ProviderConfigLossError) as exc:
        save_config({"model": dict(_MODEL), "providers": {"ai-router": dict(_AI_ROUTER)}})
    assert exc.value.lost_providers == {"spare": ["base_url", "key_env"]}
    assert (home / "config.yaml").read_bytes() == before


def test_explicit_allow_writes_after_snapshot(home: Path):
    from hermes_cli.config import read_raw_config, save_config
    cfg = home / "config.yaml"
    before = cfg.read_bytes()
    save_config(_reduced(), allow_provider_key_drop=True)
    assert cfg.read_bytes() != before
    assert read_raw_config()["providers"]["ai-router"] == {"model": "cb-default"}
    snaps = list_config_backups(cfg, "pre-shrink")
    assert len(snaps) == 1 and snaps[0].read_bytes() == before


@pytest.mark.parametrize("value", ["1", "true", "yes"])
def test_env_escape_hatch_allows(home: Path, monkeypatch, value):
    from hermes_cli.config import read_raw_config, save_config
    monkeypatch.setenv("HERMES_ALLOW_PROVIDER_KEY_DROP", value)
    save_config(_reduced())
    assert read_raw_config()["providers"]["ai-router"] == {"model": "cb-default"}
    assert len(list_config_backups(home / "config.yaml", "pre-shrink")) == 1


@pytest.mark.parametrize("value", ["0", "", "false"])
def test_falsy_env_does_not_allow(home: Path, monkeypatch, value):
    from hermes_cli.config import ProviderConfigLossError, save_config
    monkeypatch.setenv("HERMES_ALLOW_PROVIDER_KEY_DROP", value)
    with pytest.raises(ProviderConfigLossError):
        save_config(_reduced())


def test_normal_save_preserving_providers_is_unaffected(home: Path):
    from hermes_cli.config import read_raw_config, save_config
    cfg = home / "config.yaml"
    save_config({"model": dict(_MODEL), "providers": {"ai-router": {**_AI_ROUTER, "timeout": 30},
                                                      "spare": dict(_SPARE), "new": {"base_url": "http://n"}},
                 "display": {"compact": True}})
    raw = read_raw_config()
    assert raw["providers"]["ai-router"]["timeout"] == 30 and "new" in raw["providers"]
    assert list_config_backups(cfg, "pre-shrink") == []


def test_save_of_loaded_config_round_trips(home: Path):
    from hermes_cli.config import load_config, read_raw_config, save_config
    cfg = load_config()
    cfg.setdefault("display", {})["compact"] = True
    save_config(cfg)
    assert read_raw_config()["providers"]["ai-router"]["key_env"] == "AI_ROUTER_API_KEY"


def test_first_write_without_existing_config_is_unaffected(tmp_path: Path, monkeypatch):
    from hermes_cli.config import save_config
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    save_config({"providers": {"ai-router": dict(_AI_ROUTER)}})
    assert (tmp_path / "config.yaml").is_file()
