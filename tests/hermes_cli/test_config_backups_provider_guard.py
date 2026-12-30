"""``providers.<id>`` transport subkey-loss detection and the unconditional pre-shrink snapshot."""
import copy
from pathlib import Path

import pytest

from hermes_cli import config_backups
from hermes_cli.config_backups import (
    backup_before_shrink,
    detect_provider_subkey_loss,
    list_config_backups,
)

_AI_ROUTER = {
    "name": "AI Router",
    "base_url": "http://127.0.0.1:20128/v1",
    "key_env": "AI_ROUTER_API_KEY",
    "api_type": "openai",
    "model": "cb-default",
}
_ALL_TRANSPORT = ["api_type", "base_url", "key_env", "name"]


def test_providers_is_a_shrink_anchor_and_transport_subkeys_are_fixed():
    assert config_backups._SHRINK_ANCHOR_KEYS == frozenset({"model", "plugins", "delegation", "providers"})
    assert config_backups._PROVIDER_TRANSPORT_SUBKEYS == frozenset({"name", "base_url", "key_env", "api_type"})


def test_unchanged_or_grown_providers_report_no_loss():
    existing = {"providers": {"ai-router": dict(_AI_ROUTER)}}
    grown = {"providers": {"ai-router": {**_AI_ROUTER, "timeout": 30}, "other": {"base_url": "http://x"}}}
    assert detect_provider_subkey_loss(existing, copy.deepcopy(existing)) == {}
    assert detect_provider_subkey_loss(existing, grown) == {}
    # Changing a value is an edit, not a loss.
    assert detect_provider_subkey_loss(existing, {"providers": {"ai-router": {**_AI_ROUTER, "base_url": "http://y"}}}) == {}


def test_entry_reduced_to_model_only_reports_every_dropped_transport_subkey():
    existing = {"providers": {"ai-router": dict(_AI_ROUTER)}}
    proposed = {"providers": {"ai-router": {"model": "cb-default"}}}
    assert detect_provider_subkey_loss(existing, proposed) == {"ai-router": _ALL_TRANSPORT}


@pytest.mark.parametrize("blank", [None, ""])
def test_blanked_subkey_counts_as_dropped(blank):
    existing = {"providers": {"ai-router": dict(_AI_ROUTER)}}
    proposed = {"providers": {"ai-router": {**_AI_ROUTER, "key_env": blank}}}
    assert detect_provider_subkey_loss(existing, proposed) == {"ai-router": ["key_env"]}


def test_vanished_block_reports_its_present_subkeys_or_placeholder():
    existing = {"providers": {
        "ai-router": dict(_AI_ROUTER),
        "bare": {"model": "m"},                    # no transport keys at all
        "half": {"base_url": "http://h", "name": ""},  # empty name is not "present"
        "keep": {"base_url": "http://k"},
    }}
    proposed = {"providers": {"keep": {"base_url": "http://k"}, "half": "not-a-mapping"}}
    assert detect_provider_subkey_loss(existing, proposed) == {
        "ai-router": _ALL_TRANSPORT,
        "bare": ["<provider>"],
        "half": ["base_url"],
    }


@pytest.mark.parametrize("proposed", [{}, {"providers": None}, {"providers": []}, {"model": {"default": "x"}}])
def test_whole_providers_section_removed_reports_every_block(proposed):
    existing = {"providers": {"ai-router": dict(_AI_ROUTER), "bare": {}}}
    assert detect_provider_subkey_loss(existing, proposed) == {"ai-router": _ALL_TRANSPORT, "bare": ["<provider>"]}


@pytest.mark.parametrize("existing", [{}, {"providers": None}, {"providers": ["a"]}, {"providers": {"x": "str"}}])
def test_nothing_to_lose_when_existing_has_no_provider_mappings(existing):
    assert detect_provider_subkey_loss(existing, {}) == {}


def test_detection_is_pure():
    existing = {"providers": {"ai-router": dict(_AI_ROUTER)}}
    proposed = {"providers": {"ai-router": {"model": "cb-default"}}}
    before = (copy.deepcopy(existing), copy.deepcopy(proposed))
    detect_provider_subkey_loss(existing, proposed)
    assert (existing, proposed) == before


def _write_small(tmp_path: Path) -> Path:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "providers:\n  ai-router:\n    name: AI Router\n    base_url: http://127.0.0.1:20128/v1\n"
        "    key_env: AI_ROUTER_API_KEY\n    api_type: openai\n    model: cb-default\n")
    assert cfg.stat().st_size < config_backups._LARGE_BACKUP_MIN_BYTES
    return cfg


def test_small_config_with_provider_loss_still_gets_pre_shrink_snapshot(tmp_path: Path):
    cfg = _write_small(tmp_path)
    original = cfg.read_bytes()
    existing = {"providers": {"ai-router": dict(_AI_ROUTER)}}
    dest = backup_before_shrink(cfg, existing, {"providers": {"ai-router": {"model": "cb-default"}}})
    assert dest is not None and dest.read_bytes() == original
    assert list_config_backups(cfg, "pre-shrink") == [dest]


def test_small_config_with_vanished_providers_section_gets_snapshot(tmp_path: Path):
    cfg = _write_small(tmp_path)
    existing = {"providers": {"ai-router": dict(_AI_ROUTER)}, "x": 1}
    assert backup_before_shrink(cfg, existing, {"x": 1}) is not None


def test_small_config_without_provider_loss_keeps_size_short_circuit(tmp_path: Path):
    cfg = _write_small(tmp_path)
    existing = {"providers": {"ai-router": dict(_AI_ROUTER)}, "model": {"default": "a"}}
    # Drops an anchor (model) but the file is small and providers are intact: unchanged behaviour.
    assert backup_before_shrink(cfg, existing, {"providers": {"ai-router": dict(_AI_ROUTER)}}) is None
    assert list_config_backups(cfg, "pre-shrink") == []


def test_large_config_dropping_providers_anchor_is_snapshotted(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("providers:\n  bare: {}\na: 1\nb: 2\nc: 3\n" + "# pad\n" * 300)
    existing = {"providers": {"bare": {}}, "a": 1, "b": 2, "c": 3}
    assert backup_before_shrink(cfg, existing, {"a": 1, "b": 2, "c": 3}) is not None
