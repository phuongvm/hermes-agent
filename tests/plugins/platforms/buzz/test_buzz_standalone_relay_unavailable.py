"""Regression tests for Buzz _standalone_send pre-storage relay unavailability vs ambiguous errors."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms._shared import NONE, UNCERTAIN, delivery_state
from plugins.platforms.buzz import adapter as buzz_adapter

_CHANNEL = "11111111-2222-3333-4444-555555555555"


def _configure_standalone_env(monkeypatch, tmp_path) -> None:
    fake_cli = tmp_path / "buzz"
    fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("BUZZ_RELAY_URL", "https://relay.example")
    monkeypatch.setenv("BUZZ_PRIVATE_KEY", "k" * 16)
    monkeypatch.setenv("BUZZ_CLI_PATH", str(fake_cli))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stderr_payload",
    [
        # Exact production error from agent.log when buzz CLI exhausts retries against HTTP 502 gateway
        json.dumps(
            {
                "error": "delivery_unknown",
                "message": "delivery unknown: stored event (kind 9) outcome unknown after all attempts: relay error 502: error code: 502",
            }
        ),
        json.dumps({"error": "relay_error", "message": "relay error 502: Bad Gateway"}),
        json.dumps({"error": "relay_error", "message": "relay error 503: Service Unavailable"}),
        json.dumps({"error": "relay_error", "message": "relay error 530: error code: 530"}),
        json.dumps(
            {
                "error": "delivery_unknown",
                "message": "delivery unknown: stored event (kind 9) outcome unknown after all attempts: relay error 530: Cloudflare Tunnel error",
            }
        ),
        json.dumps({"error": "relay_error", "message": "tcp connect error: Connection refused (os error 111)"}),
        json.dumps(
            {
                "error": "relay_error",
                "message": "dns error: failed to lookup address information: Name or service not known",
            }
        ),
    ],
)
async def test_standalone_send_marks_pre_storage_relay_unavailability_nothing_sent(
    monkeypatch, tmp_path, stderr_payload: str
) -> None:
    """Pre-storage edge/relay unavailability (502/503/530, connect refused, DNS failure) with no receipt must allow cron reconnect redelivery."""
    _configure_standalone_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        buzz_adapter,
        "_exec_buzz",
        AsyncMock(return_value=(2, "", stderr_payload)),
    )

    result = await buzz_adapter._standalone_send(
        PlatformConfig(enabled=True, extra={}), _CHANNEL, "scheduled report"
    )

    assert result.get("error")
    assert result.get("retryable") is True
    assert delivery_state(result) == NONE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rc", "stdout_payload", "stderr_payload"),
    [
        # Ambiguous delivery_unknown WITHOUT pre-storage 502/503/530
        (
            2,
            "",
            json.dumps(
                {
                    "error": "delivery_unknown",
                    "message": "delivery unknown: stored event (kind 9) outcome unknown after all attempts: connection closed before OK",
                }
            ),
        ),
        # HTTP 504 / 500 could occur after the origin relay stored the event
        (
            2,
            "",
            json.dumps(
                {
                    "error": "delivery_unknown",
                    "message": "delivery unknown: stored event (kind 9) outcome unknown after all attempts: relay error 504: Gateway Timeout",
                }
            ),
        ),
        (
            2,
            "",
            json.dumps({"error": "relay_error", "message": "relay error 500: Internal Server Error"}),
        ),
        # Mixed timeout + 502 across attempts: attempt 1 may have stored the event
        (
            2,
            "",
            json.dumps(
                {
                    "error": "delivery_unknown",
                    "message": "attempt 1 timed out waiting for OK; attempt 2: relay error 502",
                }
            ),
        ),
        # Subprocess timeout (rc=124 from _exec_buzz)
        (
            124,
            "",
            json.dumps({"error": "timeout", "message": "buzz messages timed out after 30.0s"}),
        ),
        # Non-zero exit code despite a valid accepted receipt on stdout
        (
            2,
            json.dumps({"accepted": True, "event_id": "evt-already-stored"}),
            json.dumps({"error": "relay_error", "message": "relay error 502: error code: 502"}),
        ),
    ],
)
async def test_standalone_send_preserves_fail_closed_uncertain_for_ambiguous_errors(
    monkeypatch, tmp_path, rc: int, stdout_payload: str, stderr_payload: str
) -> None:
    """Ambiguous post-send timeouts/errors or stored receipts MUST fail closed (nothing_sent=False -> UNCERTAIN)."""
    _configure_standalone_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        buzz_adapter,
        "_exec_buzz",
        AsyncMock(return_value=(rc, stdout_payload, stderr_payload)),
    )

    result = await buzz_adapter._standalone_send(
        PlatformConfig(enabled=True, extra={}), _CHANNEL, "scheduled report"
    )

    assert result.get("error")
    assert "retryable" not in result
    assert delivery_state(result) == UNCERTAIN
