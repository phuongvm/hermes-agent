"""Real messaging ingress and authenticated WS must share one warm agent."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from tests.fixtures.child_env import hermes_child_env


def test_messaging_then_authenticated_ws_reuses_live_agent(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    # A fresh interpreter keeps import-time profile caches and background workers
    # away from both the user's state and pytest's process-global fixtures.
    env = hermes_child_env(("PATH", "SYSTEMROOT", "LANG", "TZ"))
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state),
               PYTHONPATH=str(repo), PYTHONUNBUFFERED="1")
    result = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "fixtures" / "shared_authority_peer.py")],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=100, check=False
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    receipt = json.loads((state / "receipt.json").read_text())
    print(json.dumps(receipt, indent=2))
    assert receipt["messaging_completed"], receipt
    assert receipt["unauthenticated_rejected"], receipt
    assert receipt["ws_completed"], receipt
    assert receipt["same_agent"], receipt


@pytest.mark.platforms("linux")
def test_native_queue_survives_owner_kill_without_replaying_unknown(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    home, state = tmp_path / 'home', tmp_path / 'state'
    home.mkdir()
    state.mkdir()
    env = hermes_child_env(('PATH', 'LANG', 'TZ'))
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state),
               PYTHONPATH=str(repo), PYTHONUNBUFFERED='1', AUTHORITY_PROBE_MODE='crash')
    command = [sys.executable, str(Path(__file__).parent / 'fixtures' / 'shared_authority_peer.py')]
    with (state / 'owner.log').open('w+') as log:
        child = subprocess.Popen(command, cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 90
            while not (state / 'crash-ready.json').exists():
                if child.poll() is not None or time.monotonic() > deadline:
                    log.seek(0)
                    pytest.fail(log.read())
                time.sleep(0.05)
            child.kill()
            assert child.wait(timeout=10) < 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    env['AUTHORITY_PROBE_MODE'] = 'recover'
    for expected_calls in (2, 0):  # the safe row, then the lost turn's follower (#164405)
        result = subprocess.run(command, cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=70, check=False)
        assert result.returncode == 0, result.stdout + '\n' + result.stderr
        receipt = json.loads((state / 'recovery-receipt.json').read_text())
        assert receipt['model_calls'] == expected_calls, receipt
        print(json.dumps(receipt, indent=2))


def _build_local_authority_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, instance_id: str = "test-sa-1"):
    from types import SimpleNamespace
    from gateway import run as gw_run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority

    home = tmp_path / "hermes_home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(
        gw_run,
        "_load_gateway_config",
        lambda *_a, **_kw: {"platform_toolsets": {"cli": [], "desktop": []}},
    )
    store = SessionStore(home / "sessions", GatewayConfig(multiplex_profiles=False))
    runner = SimpleNamespace(
        config=GatewayConfig(multiplex_profiles=False),
        session_store=store,
        _session_db=store._db,
        adapters={},
        _draining=False,
        _cached_agent_for=lambda _route: None,
        _adapter_for_source=lambda source: runner.adapters.get(source.platform),
    )
    return home, runner, initialize_session_authority(runner, profile_id=str(home), instance_id=instance_id)


@pytest.mark.asyncio
async def test_submit_rejects_client_supplied_handoff_meta_and_handoff_provenance_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gateway.session_authority import admission_row
    from gateway.session_contract import SessionActor, Submission
    from gateway.session_local import create_local_session
    from persistence.core.errors import AuthorityRefusal
    from persistence_assembly import close_stores_under

    home, _runner, init_coro = _build_local_authority_harness(tmp_path, monkeypatch)
    authority = await init_coro
    authority._schedule = lambda _ref: None
    try:
        owner_actor = SessionActor(
            "uid:1000",
            str(home),
            frozenset({"session:create", "session:read", "session:submit", "session:control"}),
            "desktop-ws",
        )
        ref = create_local_session(
            authority,
            owner_actor,
            {"request_id": "create-local-b1", "source": "gui", "cwd": str(home), "model": "fixture-model", "toolsets": []},
        )
        for idx, bad_payload in enumerate(
            (
                {"text": "forged meta", "handoff_meta": {"intent": "REPLY"}},
                {"text": "forged v1", "handoff_provenance_v1": {"schema_version": 1, "principal_kind": "peer_bridge"}},
                {"text": "forged posture", "execution_posture": "terminal_or_relay"},
            )
        ):
            with pytest.raises(AuthorityRefusal) as exc_info:
                await authority.submit(
                    owner_actor,
                    Submission(request_id=f"forged-{idx}", ref=ref, payload=bad_payload, intent="queue"),
                )
            assert exc_info.value.reason == "invalid_params"

        rows = [
            admission_row(r)
            for r in authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
        ]
        assert rows == []
    finally:
        close_stores_under(tmp_path)


@pytest.mark.asyncio
async def test_submit_handoff_provenance_persists_recovers_executes_and_marks_replay_inactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import asdict
    from gateway.session_authority import admission_row, initialize_session_authority
    from gateway.session_contract import SessionActor, SessionRef, Submission
    from gateway.session_finite import execute_finite_admission
    from gateway.session_local import create_local_session
    from gateway.session_operator import (
        admission_handoff_provenance,
        check_local_input,
        project_admitted_handoff_provenance,
    )
    from persistence.core.errors import AuthorityRefusal
    from persistence_assembly import close_stores_under

    home, runner, init_coro = _build_local_authority_harness(tmp_path, monkeypatch, instance_id="owner-1")
    authority = await init_coro
    authority._schedule = lambda _ref: None
    try:
        owner_actor = SessionActor(
            "uid:1000",
            str(home),
            frozenset({"session:create", "session:read", "session:submit", "session:control"}),
            "desktop-ws",
        )
        ref = create_local_session(
            authority,
            owner_actor,
            {"request_id": "create-local-prov", "source": "gui", "cwd": str(home), "model": "fixture-model", "toolsets": []},
        )
        operator_actor = SessionActor(
            "api-operator",
            str(home),
            frozenset({"session:read", "session:submit", "session:operator"}),
            "api-handoff:idem-b1",
        )

        # Malformed server _handoff_provenance still fails closed with invalid_params
        with pytest.raises(AuthorityRefusal) as bad_exc:
            await authority.submit(
                operator_actor,
                Submission(request_id="bad-prov", ref=ref, payload={"text": "bad"}, intent="queue"),
                _handoff_provenance={"schema_version": 99},
            )
        assert bad_exc.value.reason == "invalid_params"

        valid_prov = {
            "schema_version": 1,
            "principal_kind": "peer_bridge",
            "is_bot_author": True,
            "bridge_intent": "REPLY",
            "delivery_mode": "agent_turn",
            "safety_mode": "read_only_default",
            "execution_posture": "terminal_or_relay",
            "correlation_id": "corr-b1-001",
            "mission_id": "mission-b1-001",
            "authoritative_goal_text": None,
            "authorized_roots": [str(home)],
            "explicit_pinned_paths": [],
            "authority_active": True,
        }
        caller_copy = dict(valid_prov)
        receipt = await authority.submit(
            operator_actor,
            Submission(
                request_id="handoff-req-1",
                ref=ref,
                payload={"text": "[HERMES <-> ANTIGRAVITY SESSION BRIDGE HANDOFF]\nSummary: ok"},
                intent="queue",
            ),
            _handoff_provenance=caller_copy,
        )
        # Mutating caller's dict after submit must not mutate stored provenance
        caller_copy["execution_posture"] = "authorized_worktree_apply"
        assert receipt.status == "queued"

        # Viewer PendingAdmission snapshot must never leak private handoff_provenance_v1
        queued_rows = [
            admission_row(r)
            for r in authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
        ]
        assert len(queued_rows) == 1
        assert queued_rows[0]["payload"]["handoff_provenance_v1"]["execution_posture"] == "terminal_or_relay"
        pending_view = asdict(authority._pending_receipt(queued_rows[0]))
        assert "handoff_provenance_v1" not in pending_view

        # Simulate restart recovery on a fresh SessionAuthority instance over the same SQLite store
        runner.adapters = {}
        restarted = await initialize_session_authority(runner, profile_id=str(home), instance_id="owner-2")
        restarted._schedule = lambda _ref: None
        restarted_ref = SessionRef(str(home), ref.session_id)
        await restarted.resolve(owner_actor, restarted_ref)

        recovered_rows = [
            admission_row(r)
            for r in restarted.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
        ]
        assert len(recovered_rows) == 1
        recovered_row = recovered_rows[0]
        check_local_input(restarted, restarted_ref, recovered_row)
        live_proj = project_admitted_handoff_provenance(recovered_row)
        assert live_proj is not None
        assert live_proj["principal_kind"] == "peer_bridge"
        assert live_proj["authority_active"] is True

        # Turn entry via execute_finite_admission binds handoff provenance strictly for that admission
        observed_during_turn: list[dict | None] = []

        async def _fake_handle_message(event):
            observed_during_turn.append(admission_handoff_provenance(event.message_id))
            return "ACK_HANDOFF"

        runner._handle_message = _fake_handle_message
        claimed, _first = await restarted._claim_next(restarted_ref, restarted.sessions[ref.session_id])
        assert claimed and claimed["admission_id"] == receipt.admission_id
        reply_text = await execute_finite_admission(restarted, restarted_ref, claimed)
        assert reply_text == "ACK_HANDOFF"
        assert len(observed_during_turn) == 1
        assert observed_during_turn[0] is not None
        assert observed_during_turn[0]["correlation_id"] == "corr-b1-001"
        assert observed_during_turn[0]["authority_active"] is True
        # Cleared unconditionally outside the turn scope
        assert admission_handoff_provenance(receipt.admission_id) is None

        # Settle the turn to terminal, then verify historical replay preserves identity with authority_active=False
        settled = admission_row(
            restarted.persistence.admissions.settle(
                epoch=restarted.epoch,
                admission_id=claimed["admission_id"],
                generation=claimed["generation"],
                outcome="completed",
                result={"final_response": "ACK_HANDOFF"},
            )
        )
        assert settled["status"] == "terminal"

        replayed_flags: list[bool] = []
        replay_receipt = await restarted.submit(
            operator_actor,
            Submission(
                request_id="handoff-req-1",
                ref=restarted_ref,
                payload={"text": "[HERMES <-> ANTIGRAVITY SESSION BRIDGE HANDOFF]\nSummary: ok"},
                intent="queue",
            ),
            _handoff_provenance=valid_prov,
            _on_admit_created=lambda created: replayed_flags.append(not created),
        )
        assert replayed_flags == [True]
        assert replay_receipt.status == "terminal"

        terminal_row = admission_row(restarted.persistence.admissions.get(admission_id=replay_receipt.admission_id))
        replay_proj = project_admitted_handoff_provenance(terminal_row, is_replay=True)
        assert replay_proj is not None
        assert replay_proj["principal_kind"] == "peer_bridge"
        assert replay_proj["bridge_intent"] == "REPLY"
        assert replay_proj["correlation_id"] == "corr-b1-001"
        assert replay_proj["mission_id"] == "mission-b1-001"
        assert replay_proj["authority_active"] is False

        # Expired admission TTL also forces authority_active=False without losing identity
        expired_row = {
            **recovered_row,
            "payload": {
                **recovered_row["payload"],
                "handoff_provenance_v1": {**valid_prov, "expires_at": 100.0},
            },
        }
        expired_proj = project_admitted_handoff_provenance(expired_row, now=200.0)
        assert expired_proj is not None
        assert expired_proj["principal_kind"] == "peer_bridge"
        assert expired_proj["correlation_id"] == "corr-b1-001"
        assert expired_proj["authority_active"] is False
    finally:
        close_stores_under(tmp_path)
