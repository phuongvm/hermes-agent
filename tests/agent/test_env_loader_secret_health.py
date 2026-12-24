"""W0.2 + W1.2 + W1.4: secret-source failure observability and degraded re-pull self-heal.

Seams under test: ``env_loader.load_hermes_dotenv`` / ``hydrate_profile_secret_sources`` (the passes),
``secret_source_health.health`` (what ``/api/status`` reads) and the ``secret_source_failed`` log line.
"""

from __future__ import annotations

import logging
import os

import pytest

from hermes_cli import env_loader, secret_source_health

SECRET_A = "sk-vault-value-aaaa"
SECRET_B = "sk-vault-value-bbbb"


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from agent.secret_sources import registry as reg_module

    clock = _Clock()
    monkeypatch.setattr(secret_source_health, "_clock", clock)
    env_loader.reset_secret_source_cache()
    reg_module._reset_registry_for_tests()
    for name in ("HONCHO_API_KEY", "GLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    yield clock
    env_loader.reset_secret_source_cache()
    reg_module._reset_registry_for_tests()
    for name in ("HONCHO_API_KEY", "GLM_API_KEY"):
        os.environ.pop(name, None)


def _vault(state: dict):
    """A mapped vault source; ``state['mode']`` is ``ok`` | ``locked`` | ``partial``; counts fetches."""
    from agent.secret_sources import registry as reg_module
    from agent.secret_sources.base import ErrorKind, FetchResult, SecretSource

    class _FakeVw(SecretSource):
        name = "fakevw"
        label = "Fake Vaultwarden"
        shape = "mapped"
        override_existing_default = True

        def fetch(self, cfg, home_path):
            state["fetches"] = state.get("fetches", 0) + 1
            if state["mode"] == "locked":
                return FetchResult().fail("Vault is locked", ErrorKind.AUTH_FAILED)
            if state["mode"] == "partial":
                return FetchResult(secrets={"GLM_API_KEY": SECRET_B})
            return FetchResult(secrets={"HONCHO_API_KEY": SECRET_A, "GLM_API_KEY": SECRET_B})

    reg_module.register_source(_FakeVw(), replace=True)


def _home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / ".env").write_text("HONCHO_API_KEY=__VAULTWARDEN_MANAGED__\n", encoding="utf-8")
    (home / "config.yaml").write_text(
        "secrets:\n"
        "  fakevw:\n"
        "    enabled: true\n"
        "    override_existing: true\n"
        "    env:\n"
        "      HONCHO_API_KEY: honcho-ref\n"
        "      GLM_API_KEY: glm-ref\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _failure_lines(caplog):
    return [r.getMessage() for r in caplog.records if "secret_source_failed" in r.getMessage()]


def test_locked_boot_logs_names_only_and_reports_degraded(tmp_path, monkeypatch, caplog):
    home = _home(tmp_path, monkeypatch)
    _vault({"mode": "locked"})
    caplog.set_level(logging.INFO, logger="hermes_cli.env_loader")

    env_loader.load_hermes_dotenv(hermes_home=home)

    lines = _failure_lines(caplog)
    assert len(lines) == 1
    assert "source=fakevw" in lines[0]
    assert "kind=auth_failed" in lines[0]
    assert "preserved=0" in lines[0]
    assert "missing=[GLM_API_KEY,HONCHO_API_KEY]" in lines[0]
    assert SECRET_A not in caplog.text and SECRET_B not in caplog.text
    assert secret_source_health.health(home) == {
        "status": "degraded", "failed_sources": ["fakevw"], "preserved_count": 0,
        "missing_count": 2, "retry_in_s": 30,
    }
    assert "missing" not in secret_source_health.health(home)  # public shape carries no names


def test_failed_repull_reports_preserved_count(tmp_path, monkeypatch, caplog):
    home = _home(tmp_path, monkeypatch)
    state = {"mode": "ok"}
    _vault(state)
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert secret_source_health.health(home)["status"] == "ok"

    state["mode"] = "locked"
    caplog.set_level(logging.WARNING, logger="hermes_cli.env_loader")
    env_loader.reset_secret_source_cache(home)  # cron per-fire re-pull
    env_loader.load_hermes_dotenv(hermes_home=home)

    assert os.environ["HONCHO_API_KEY"] == SECRET_A  # preservation still engages
    lines = _failure_lines(caplog)
    assert len(lines) == 1 and "preserved=2" in lines[0] and "missing=[]" in lines[0]
    health = secret_source_health.health(home)
    assert (health["status"], health["preserved_count"], health["missing_count"]) == ("degraded", 2, 0)
    assert SECRET_A not in caplog.text


def test_ok_source_that_leaves_a_declared_name_unresolved_is_degraded(tmp_path, monkeypatch, caplog):
    home = _home(tmp_path, monkeypatch)
    _vault({"mode": "partial"})
    caplog.set_level(logging.WARNING, logger="hermes_cli.env_loader")

    env_loader.load_hermes_dotenv(hermes_home=home)

    health = secret_source_health.health(home, include_names=True)
    assert health["status"] == "degraded"
    assert health["failed_sources"] == []
    assert health["missing"] == ["HONCHO_API_KEY"]
    assert "missing=[HONCHO_API_KEY]" in _failure_lines(caplog)[0]


def test_failure_warning_is_rate_limited_per_home(tmp_path, monkeypatch, caplog, _clean):
    home = _home(tmp_path, monkeypatch)
    _vault({"mode": "locked"})
    caplog.set_level(logging.WARNING, logger="hermes_cli.env_loader")

    for _ in range(3):  # three cron fires inside one window
        env_loader.reset_secret_source_cache(home)
        env_loader.load_hermes_dotenv(hermes_home=home)
        _clean.now += 10
    assert len(_failure_lines(caplog)) == 1

    _clean.now += secret_source_health.FAILURE_LOG_WINDOW_S
    env_loader.reset_secret_source_cache(home)
    env_loader.load_hermes_dotenv(hermes_home=home)
    lines = _failure_lines(caplog)
    assert len(lines) == 2 and "suppressed=2" in lines[1]


def test_degraded_home_repulls_with_backoff_and_self_heals_without_restart(
    tmp_path, monkeypatch, caplog, _clean
):
    home = _home(tmp_path, monkeypatch)
    state = {"mode": "locked"}
    _vault(state)
    caplog.set_level(logging.INFO, logger="hermes_cli.env_loader")

    env_loader.load_hermes_dotenv(hermes_home=home)  # boot with the vault locked
    assert state["fetches"] == 1

    env_loader.load_hermes_dotenv(hermes_home=home)  # next turn, inside the 30 s backoff
    assert state["fetches"] == 1

    _clean.now += 31
    env_loader.load_hermes_dotenv(hermes_home=home)  # re-pull, still locked -> backoff doubles to 60 s
    assert state["fetches"] == 2
    _clean.now += 31
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert state["fetches"] == 2

    state["mode"] = "ok"  # operator unlocks the vault (fresh session.env)
    _clean.now += 30
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert state["fetches"] == 3
    assert os.environ["HONCHO_API_KEY"] == SECRET_A
    assert env_loader.get_secret_source_values(home)["GLM_API_KEY"] == SECRET_B
    assert secret_source_health.health(home) == {
        "status": "ok", "failed_sources": [], "preserved_count": 0, "missing_count": 0,
    }
    assert any("secret_source_recovered" in r.getMessage() for r in caplog.records)

    _clean.now += 10_000  # healthy homes never re-pull on their own
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert state["fetches"] == 3


def test_repull_backoff_is_capped_at_five_minutes(tmp_path, monkeypatch, _clean):
    home = _home(tmp_path, monkeypatch)
    state = {"mode": "locked"}
    _vault(state)
    env_loader.load_hermes_dotenv(hermes_home=home)
    delays = []
    for _ in range(6):
        delays.append(secret_source_health.health(home)["retry_in_s"])
        _clean.now += delays[-1]
        env_loader.load_hermes_dotenv(hermes_home=home)
    assert delays == [30, 60, 120, 240, 300, 300]
    assert state["fetches"] == 7


def test_routed_profile_hydration_records_health_and_recovers(tmp_path, monkeypatch, caplog):
    home = _home(tmp_path, monkeypatch)
    state = {"mode": "locked"}
    _vault(state)
    caplog.set_level(logging.WARNING, logger="hermes_cli.env_loader")

    assert env_loader.hydrate_profile_secret_sources(home) == {}
    assert secret_source_health.health(home)["status"] == "degraded"
    assert "missing=[GLM_API_KEY,HONCHO_API_KEY]" in _failure_lines(caplog)[0]

    state["mode"] = "ok"  # the routed path keeps retrying every turn (existing contract)
    values = env_loader.hydrate_profile_secret_sources(home)
    assert values == {"HONCHO_API_KEY": SECRET_A, "GLM_API_KEY": SECRET_B}
    assert secret_source_health.health(home)["status"] == "ok"


def test_home_without_secret_sources_reports_no_component(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    env_loader.load_hermes_dotenv(hermes_home=home)
    assert secret_source_health.health(home) is None


def test_locked_boot_multiplex_self_heals_via_hydrate_profile_secret_sources(
    tmp_path, monkeypatch, _clean
):
    """Launch home boots locked (latched in ``_APPLIED_HOMES``), multiplex activates, then after the
    30 s backoff ``hydrate_profile_secret_sources`` re-pulls and ``launch_secret_scope`` serves the
    recovered vault values without a Gateway restart."""
    from agent import secret_scope
    from tui_gateway import launch_profile_policy as policy

    monkeypatch.setattr(policy, "_snapshot", None)
    monkeypatch.setattr(policy, "_snapshot_dotenv_record", {})
    monkeypatch.setattr(policy, "_snapshot_dotenv_names", frozenset())
    monkeypatch.setattr(policy, "_source_writes", {})

    home = _home(tmp_path, monkeypatch)
    state = {"mode": "locked"}
    _vault(state)

    was_active = secret_scope.is_multiplex_active()
    try:
        env_loader.load_hermes_dotenv(hermes_home=home)
        policy.activate_multi_profile_hosting()
        assert state["fetches"] == 1
        assert secret_source_health.health(home)["status"] == "degraded"

        # Within 30 s backoff, routed/turn hydration does not hammer the vault CLI.
        assert env_loader.hydrate_profile_secret_sources(home) == {}
        assert state["fetches"] == 1

        # Vault unlocks after backoff; hydrate_profile_secret_sources unlatches and heals launch scope.
        state["mode"] = "ok"
        _clean.now += 31
        hydrated = env_loader.hydrate_profile_secret_sources(home)
        assert state["fetches"] == 2
        assert hydrated == {"HONCHO_API_KEY": SECRET_A, "GLM_API_KEY": SECRET_B}
        scope = policy.launch_secret_scope(home)
        assert scope["HONCHO_API_KEY"] == SECRET_A
        assert scope["GLM_API_KEY"] == SECRET_B
        assert secret_source_health.health(home)["status"] == "ok"
    finally:
        secret_scope.set_multiplex_active(was_active)


def test_transient_vs_non_transient_failure_kinds_and_public_health_shape(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()

    for kind in ("network", "timeout", "rate_limited"):
        secret_source_health.record_pass(
            home,
            failed={"vaultwarden": kind},
            missing=["HERMES_DASHBOARD_OIDC_CLIENT_SECRET"],
            preserved=0,
        )
        assert secret_source_health.transient_failed_sources(home) == {"vaultwarden": kind}
        assert secret_source_health.failed_source_kinds(home) == {"vaultwarden": kind}
        public_health = secret_source_health.health(home)
        authed_health = secret_source_health.health(home, include_names=True)
        assert "failed_kinds" not in public_health
        assert "missing" not in public_health
        assert "failed_kinds" not in authed_health
        assert authed_health["missing"] == ["HERMES_DASHBOARD_OIDC_CLIENT_SECRET"]

    for non_transient in (
        "not_configured",
        "auth_failed",
        "auth_expired",
        "ref_invalid",
        "binary_missing",
        "internal",
        "empty_value",
    ):
        secret_source_health.record_pass(
            home,
            failed={"vaultwarden": non_transient},
            missing=["HERMES_DASHBOARD_OIDC_CLIENT_SECRET"],
            preserved=0,
        )
        assert secret_source_health.transient_failed_sources(home) == {}
        assert secret_source_health.failed_source_kinds(home) == {"vaultwarden": non_transient}

    # Healthy pass clears recorded failure kinds.
    secret_source_health.record_pass(home, failed={}, missing=[], preserved=0)
    assert secret_source_health.transient_failed_sources(home) == {}
    assert secret_source_health.failed_source_kinds(home) == {}

    # forget(home) and forget() clear recorded failure kinds.
    secret_source_health.record_pass(home, failed={"vaultwarden": "network"}, missing=[], preserved=0)
    assert secret_source_health.transient_failed_sources(home) == {"vaultwarden": "network"}
    secret_source_health.forget(home)
    assert secret_source_health.transient_failed_sources(home) == {}
    assert secret_source_health.failed_source_kinds(home) == {}


def test_secret_boot_retry_active_reentrancy_and_home_isolation(tmp_path):
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    home_a.mkdir()
    home_b.mkdir()

    assert secret_source_health.is_secret_boot_retry_active(home_a) is False
    assert secret_source_health.is_secret_boot_retry_active(home_b) is False

    with secret_source_health.secret_boot_retry_active(home_a):
        assert secret_source_health.is_secret_boot_retry_active(home_a) is True
        assert secret_source_health.is_secret_boot_retry_active(home_b) is False
        with pytest.raises(RuntimeError, match="boom"):
            with secret_source_health.secret_boot_retry_active(home_a):
                assert secret_source_health.is_secret_boot_retry_active(home_a) is True
                raise RuntimeError("boom")
        assert secret_source_health.is_secret_boot_retry_active(home_a) is True

    assert secret_source_health.is_secret_boot_retry_active(home_a) is False
