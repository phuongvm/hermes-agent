"""Vaultwarden/1Password/Vault URI reference and angle-bracket placeholder exemptions for agent.redact."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKTREE_ROOT) != sys.path[0]:
    if str(WORKTREE_ROOT) in sys.path:
        sys.path.remove(str(WORKTREE_ROOT))
    sys.path.insert(0, str(WORKTREE_ROOT))

for _mod_name in list(sys.modules):
    if _mod_name == "agent" or _mod_name.startswith(("agent.", "gateway.", "hermes_cli.")) or _mod_name in {
        "gateway",
        "hermes_cli",
    }:
        _mod = sys.modules[_mod_name]
        _mod_file = getattr(_mod, "__file__", None)
        if _mod_file and not Path(_mod_file).resolve().is_relative_to(WORKTREE_ROOT):
            del sys.modules[_mod_name]

agent_redact = importlib.import_module("agent.redact")
agent_redact_headers = importlib.import_module("agent.redact_headers")

assert Path(agent_redact.__file__).resolve().is_relative_to(WORKTREE_ROOT)
assert Path(agent_redact_headers.__file__).resolve().is_relative_to(WORKTREE_ROOT)

from agent.redact import (  # noqa: E402
    redact_code_output,
    redact_for_egress,
    redact_sensitive_text,
    redact_terminal_output,
)
from agent.redact_headers import is_reference_value  # noqa: E402


@pytest.fixture(autouse=True)
def _enable_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERMES_REDACT_SECRETS", raising=False)
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)


def test_worktree_import_guard_resolves_inside_worktree() -> None:
    assert Path(agent_redact.__file__).resolve().is_relative_to(WORKTREE_ROOT)
    assert Path(agent_redact_headers.__file__).resolve().is_relative_to(WORKTREE_ROOT)


@pytest.mark.parametrize(
    "uri",
    [
        "vw://collections/Apps%2Fupcycl-dev/notes/UPCYCL_DEV_OPENAI_API_KEY",
        "vw://orgs/Inspire-Robotics/collections/Apps%2Fupcycl-dev/notes/UPCYCL_DEV_OPENAI_API_KEY",
        "vw://orgs/acme/openai-prod",
        "op://vault/item/field",
        "op://Engineering/3f2a9c1e1b2c4d5e8f90/password",
        "vault://secret/data/app#api_key",
        '"vw://collections/Apps%2Fupcycl-dev/notes/UPCYCL_DEV_OPENAI_API_KEY"',
        "'op://vault/item/field'",
    ],
)
def test_is_reference_value_accepts_secret_uri_schemes(uri: str) -> None:
    assert is_reference_value(uri) is True


@pytest.mark.parametrize(
    "bad_value",
    [
        "vw://",
        "op://",
        "vault://",
        "vw://collections/Apps%2Fupcycl-dev/notes/KEY with-space",
        "https://keeper.ptdev.vip/api",
        "sk-" + "proj-" + ("a" * 28),
    ],
)
def test_is_reference_value_rejects_whitespace_empty_or_non_secret_schemes(bad_value: str) -> None:
    assert is_reference_value(bad_value) is False


@pytest.mark.parametrize(
    "sample",
    [
        "OPENAI_API_KEY=vw://collections/Apps%2Fupcycl-dev/notes/UPCYCL_DEV_OPENAI_API_KEY",
        'OPENAI_API_KEY="vw://collections/Apps%2Fupcycl-dev/notes/UPCYCL_DEV_OPENAI_API_KEY"',
        "OPENAI_API_KEY=vw://orgs/acme/openai-prod",
        "API_KEY=op://vault/item/field",
        "TOKEN=vault://secret/data/app",
        "Authorization: Bearer vw://collections/Apps%2Fupcycl-dev/notes/UPCYCL_DEV_OPENAI_API_KEY",
        "x-api-key: op://vault/item/field",
        '{"x-api-key": "vault://secret/data/app"}',
        '{"OPENAI_API_KEY": "vw://collections/Apps%2Fupcycl-dev/notes/UPCYCL_DEV_OPENAI_API_KEY"}',
        "api_key: vw://notes/UPCYCL_DEV_OPENAI_API_KEY",
        "cmd --api-key=vw://collections/Apps%2Fupcycl-dev/notes/UPCYCL_DEV_OPENAI_API_KEY",
    ],
)
def test_secret_reference_uris_pass_unmodified_across_redaction_surfaces(sample: str) -> None:
    assert redact_sensitive_text(sample, force=True) == sample
    assert redact_sensitive_text(sample, force=True, secret_file=True) == sample
    assert redact_sensitive_text(sample, force=True, file_read=True, secret_file=True) == sample
    assert redact_terminal_output(sample, "cat .env", force=True) == sample
    assert redact_code_output(sample, force=True) == sample


@pytest.mark.parametrize(
    "sample",
    [
        "API_KEY=<your-api-key-here>",
        'API_KEY="<your-api-key-here>"',
        "OPENAI_API_KEY=<placeholder>",
        "SECRET_TOKEN=<insert-oauth2-token-here>",
        "SERVICE_API_KEY=<SVC>_<ENV>_<VAR>",
        "API_KEY=YOUR_API_KEY_HERE",
        "API_KEY=xxx",
        "API_KEY=***",
        "API_KEY=...",
        "CHECKSUM=sha256:" + ("a1b2" * 16),
        "GIT_COMMIT=" + ("deadbeef" * 5),
        "OPENAI_API_KEY=${OPENAI_API_KEY}",
        "-----BEGIN PGP PUBLIC KEY BLOCK-----\nVersion: GnuPG\n\nmQENBF00000BCAD00000\n-----END PGP PUBLIC KEY BLOCK-----",
    ],
)
def test_placeholders_hashes_git_shas_env_refs_and_pgp_public_keys_pass_unmodified(sample: str) -> None:
    assert redact_sensitive_text(sample, force=True) == sample
    assert redact_for_egress(sample) == sample


def test_vendor_tokens_private_keys_and_non_placeholder_angle_secrets_still_redact() -> None:
    sk_tok = "sk-" + "proj-" + ("x9A" * 12)
    gh_tok = "ghp_" + ("B7k" * 12)
    g_tok = "AIza" + ("Sy9_mN2pQ4r" * 3) + "AbCd"
    opaque_secret = "Zq8xR2vT9pL4mN7kW3yF6hJ1"
    pgp_priv = (
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\n"
        "lQdGBF00000BEAC99999secretmaterial\n"
        "-----END PGP PRIVATE KEY BLOCK-----"
    )
    pem_priv = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        + ("b3BlbnNzaC1rZXktdjEAAAAABG5vbmU=" * 3)
        + "\n-----END OPENSSH PRIVATE KEY-----"
    )

    for raw, leaked in (
        (f"OPENAI_API_KEY={sk_tok}", sk_tok[10:]),
        (f"GITHUB_TOKEN={gh_tok}", gh_tok[10:]),
        (f"GOOGLE_API_KEY={g_tok}", g_tok[10:]),
        (f"OPENAI_API_KEY={opaque_secret}", opaque_secret[8:-4]),
        (pgp_priv, "secretmaterial"),
        (pem_priv, "b3BlbnNzaC1rZXktdjE"),
        ('{"signing_key": "<hunter2>"}', "<hunter2>"),
        ("private_key: <p@ss>", "<p@ss>"),
    ):
        redacted = redact_sensitive_text(raw, force=True)
        assert redacted != raw
        assert leaked not in redacted
