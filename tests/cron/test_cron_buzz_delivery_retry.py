"""Bounded transient Buzz cron delivery retry (<= 2 retries within <= 15m window)."""
from types import SimpleNamespace
from unittest.mock import patch

from cron import delivery_outcome
from cron import incidents
from cron import scheduler_delivery as sd


def _make_target(platform_name="buzz"):
    return SimpleNamespace(
        platform_name=platform_name,
        chat_id="99a15dd8-a684-4d66-8e66-bd388fc07cc0",
        thread_id=None,
        where=f"{platform_name}:99a15dd8-a684-4d66-8e66-bd388fc07cc0",
        live_adapter_ready=True,
        live_retryable=None,
        live_error=None,
        standalone_in_flight=False,
        force_document=False,
        run_session_id=None,
        job={"id": "job-buzz-1", "name": "Buzz Test"},
    )


def _patch_delivery_env(monkeypatch, target):
    monkeypatch.setattr(sd, "_resolve_delivery_targets", lambda *a, **k: [{"platform": target.platform_name, "chat_id": target.chat_id}])
    monkeypatch.setattr(sd, "_should_wrap_cron_response", lambda *a, **k: False)
    monkeypatch.setattr(sd, "_cron_delivery_notify_enabled", lambda *a, **k: False)
    monkeypatch.setattr(sd, "_cron_mirror_delivery_enabled", lambda *a, **k: False)
    monkeypatch.setattr(sd, "_prepare_target_delivery", lambda *a, **k: target)
    monkeypatch.setattr(sd, "_record_delivery_verification", lambda *a, **k: None)
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: {})
    monkeypatch.setattr("gateway.media_policy.apply_media_policy_env", lambda *a, **k: None)
    monkeypatch.setattr("gateway.warning_notifications.warning_notifications_enabled", lambda *a, **k: True)
    monkeypatch.setattr("cron.scheduler.load_config", lambda: {})


def test_buzz_transient_retry_recovers_and_resolves_incident(tmp_path, monkeypatch):
    db_file = tmp_path / "executions.db"
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", db_file)
    inc_id, _ = incidents.upsert_incident(
        "job-buzz-1", "output delivery to buzz:99a15dd8-a684-4d66-8e66-bd388fc07cc0 failed",
        failure_type=incidents.DELIVERY_FAILURE_TYPE,
    )
    assert incidents.get_incident(inc_id)["state"] == "detected"

    target = _make_target("buzz")
    _patch_delivery_env(monkeypatch, target)
    attempts = []
    sleeps = []

    def fake_live(t, content, media, *, target_errors, delivery_errors, unverified_targets):
        attempts.append("live")
        if len(attempts) == 1:
            t.live_retryable = True
            t.live_error = "buzz relay temporarily unavailable"
            target_errors.append(t.live_error)
            return False
        t.live_retryable = None
        t.live_error = None
        return True

    monkeypatch.setattr(sd, "_deliver_via_live_adapter", fake_live)
    monkeypatch.setattr(sd, "_deliver_standalone", lambda *a, **k: False)
    monkeypatch.setattr(sd, "_buzz_monotonic", lambda: 0.0)
    monkeypatch.setattr(sd, "_buzz_sleep", lambda secs: sleeps.append(secs))

    err = sd._deliver_result(target.job, "hello buzz", adapters={}, loop=object())
    assert err is None
    assert len(attempts) == 2
    assert sleeps == [sd.BUZZ_TRANSIENT_BACKOFF_SECONDS[0]]

    delivery_outcome.record_delivery_result(target.job, "exec-1", err)
    assert incidents.get_incident(inc_id)["state"] == "resolved"


def test_buzz_transient_retry_capped_at_two_retries(monkeypatch):
    target = _make_target("buzz")
    _patch_delivery_env(monkeypatch, target)
    attempts = []
    sleeps = []
    standalone_calls = []

    def fake_live(t, content, media, *, target_errors, delivery_errors, unverified_targets):
        attempts.append("live")
        t.live_retryable = True
        t.live_error = "relay timeout (code 2)"
        target_errors.append(t.live_error)
        return False

    def fake_standalone(_t, _c, _m, target_errors, delivery_errors):
        standalone_calls.append(1)
        delivery_errors.extend(target_errors)
        return False

    monkeypatch.setattr(sd, "_deliver_via_live_adapter", fake_live)
    monkeypatch.setattr(sd, "_deliver_standalone", fake_standalone)
    monkeypatch.setattr(sd, "_buzz_monotonic", lambda: 0.0)
    monkeypatch.setattr(sd, "_buzz_sleep", lambda secs: sleeps.append(secs))

    err = sd._deliver_result(target.job, "hello buzz", adapters={}, loop=object())
    assert len(attempts) == 3  # 1 initial + 2 retries
    assert len(sleeps) == 2
    assert len(standalone_calls) == 1
    assert err is not None and "relay timeout" in err


def test_buzz_transient_retry_stops_at_15m_freshness_window(monkeypatch):
    target = _make_target("buzz")
    _patch_delivery_env(monkeypatch, target)
    attempts = []
    sleeps = []
    clock = iter([0.0, 895.0, 905.0])  # only 5s left (< 15s backoff)

    def fake_live(t, content, media, *, target_errors, delivery_errors, unverified_targets):
        attempts.append("live")
        t.live_retryable = True
        t.live_error = "relay transient"
        target_errors.append(t.live_error)
        return False

    monkeypatch.setattr(sd, "_deliver_via_live_adapter", fake_live)
    monkeypatch.setattr(sd, "_deliver_standalone", lambda _t, _c, _m, te, de: (de.extend(te), False)[1])
    monkeypatch.setattr(sd, "_buzz_monotonic", lambda: next(clock, 950.0))
    monkeypatch.setattr(sd, "_buzz_sleep", lambda secs: sleeps.append(secs))

    err = sd._deliver_result(target.job, "hello buzz", adapters={}, loop=object())
    assert len(attempts) == 1
    assert sleeps == []
    assert err is not None


def test_buzz_non_retryable_failure_does_not_retry(monkeypatch):
    target = _make_target("buzz")
    _patch_delivery_env(monkeypatch, target)
    attempts = []
    sleeps = []

    def fake_live(t, content, media, *, target_errors, delivery_errors, unverified_targets):
        attempts.append("live")
        t.live_retryable = False
        t.live_error = "channel not found"
        target_errors.append(t.live_error)
        return False

    monkeypatch.setattr(sd, "_deliver_via_live_adapter", fake_live)
    monkeypatch.setattr(sd, "_deliver_standalone", lambda _t, _c, _m, te, de: (de.extend(te), False)[1])
    monkeypatch.setattr(sd, "_buzz_monotonic", lambda: 0.0)
    monkeypatch.setattr(sd, "_buzz_sleep", lambda secs: sleeps.append(secs))

    err = sd._deliver_result(target.job, "hello buzz", adapters={}, loop=object())
    assert len(attempts) == 1
    assert sleeps == []
    assert err is not None


def test_buzz_live_retryable_resets_each_attempt_and_clears_transient_errors(monkeypatch):
    target = _make_target("buzz")
    _patch_delivery_env(monkeypatch, target)
    attempts = []
    sleeps = []

    def fake_live_leaves_none_on_second(t, content, media, *, target_errors, delivery_errors, unverified_targets):
        attempts.append("live")
        if len(attempts) == 1:
            t.live_retryable = True
            t.live_error = "transient relay blip"
            target_errors.append(t.live_error)
            delivery_errors.append("transient partial error from attempt 1")
            unverified_targets.append(t.where)
            return False
        # Attempt 2 fails on a path that does NOT overwrite t.live_retryable (e.g. loop scheduling None)
        target_errors.append("live adapter event loop scheduling failed")
        return False

    monkeypatch.setattr(sd, "_deliver_via_live_adapter", fake_live_leaves_none_on_second)
    monkeypatch.setattr(sd, "_deliver_standalone", lambda _t, _c, _m, te, de: (de.extend(te), False)[1])
    monkeypatch.setattr(sd, "_buzz_monotonic", lambda: 0.0)
    monkeypatch.setattr(sd, "_buzz_sleep", lambda secs: sleeps.append(secs))

    err = sd._deliver_result(target.job, "hello buzz", adapters={}, loop=object())
    assert len(attempts) == 2  # Must stop after attempt 2 without stale True causing a 3rd attempt
    assert len(sleeps) == 1
    assert err is not None

    # Also verify attempt-1 transient delivery_errors/unverified_targets are cleared when attempt 2 succeeds
    target_ok = _make_target("buzz")
    _patch_delivery_env(monkeypatch, target_ok)
    rec_attempts = []
    verified_recorded = []
    monkeypatch.setattr(sd, "_record_delivery_verification", lambda _j, uv: verified_recorded.append(list(uv)))

    def fake_live_recovers(t, content, media, *, target_errors, delivery_errors, unverified_targets):
        rec_attempts.append("live")
        if len(rec_attempts) == 1:
            t.live_retryable = True
            t.live_error = "transient relay blip"
            target_errors.append(t.live_error)
            delivery_errors.append("transient attempt 1 error")
            unverified_targets.append(t.where)
            return False
        return True

    monkeypatch.setattr(sd, "_deliver_via_live_adapter", fake_live_recovers)
    err_ok = sd._deliver_result(target_ok.job, "hello buzz", adapters={}, loop=object())
    assert err_ok is None
    assert len(rec_attempts) == 2
    assert verified_recorded == [[]]


def test_buzz_standalone_cli_transient_retry_recovers_and_resolves_incident(tmp_path, monkeypatch):
    db_file = tmp_path / "executions.db"
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", db_file)
    inc_id, _ = incidents.upsert_incident(
        "job-buzz-1", "output delivery to buzz:99a15dd8-a684-4d66-8e66-bd388fc07cc0 failed",
        failure_type=incidents.DELIVERY_FAILURE_TYPE,
    )
    assert incidents.get_incident(inc_id)["state"] == "detected"

    target = _make_target("buzz")
    target.live_adapter_ready = False
    target.is_relay = False
    target.mirror_text = "hello standalone buzz"
    target.mirror_this_target = False
    target.origin_user_id = None
    _patch_delivery_env(monkeypatch, target)
    monkeypatch.setattr(sd, "record_cron_delivery", lambda *a, **k: None)
    monkeypatch.setattr(sd, "_maybe_mirror_cron_delivery", lambda *a, **k: None)

    standalone_attempts = []
    sleeps = []

    def fake_standalone_send(t, content, media_files):
        standalone_attempts.append(content)
        if len(standalone_attempts) == 1:
            return {"error": "Buzz standalone send failed: relay error (exit 2)"}, None
        return {"success": True, "message_id": "evt_standalone_ok"}, None

    monkeypatch.setattr(sd, "_standalone_send", fake_standalone_send)
    monkeypatch.setattr(sd, "_buzz_monotonic", lambda: 0.0)
    monkeypatch.setattr(sd, "_buzz_sleep", lambda secs: sleeps.append(secs))

    err = sd._deliver_result(target.job, "hello standalone buzz", adapters=None, loop=None)
    assert err is None
    assert len(standalone_attempts) == 2
    assert sleeps == [sd.BUZZ_TRANSIENT_BACKOFF_SECONDS[0]]

    delivery_outcome.record_delivery_result(target.job, "exec-sa-1", err)
    assert incidents.get_incident(inc_id)["state"] == "resolved"


def test_buzz_standalone_cli_non_retryable_does_not_retry(monkeypatch):
    target = _make_target("buzz")
    target.live_adapter_ready = False
    target.is_relay = False
    target.mirror_text = "hello standalone buzz"
    target.mirror_this_target = False
    target.origin_user_id = None
    _patch_delivery_env(monkeypatch, target)
    monkeypatch.setattr(sd, "record_cron_delivery", lambda *a, **k: None)
    monkeypatch.setattr(sd, "_queue_for_live_reconnect", lambda *a, **k: False)

    standalone_attempts = []
    sleeps = []

    def fake_standalone_send(t, content, media_files):
        standalone_attempts.append(content)
        return {"error": "Buzz standalone send: BUZZ_PRIVATE_KEY must be configured", "retryable": False}, None

    monkeypatch.setattr(sd, "_standalone_send", fake_standalone_send)
    monkeypatch.setattr(sd, "_buzz_monotonic", lambda: 0.0)
    monkeypatch.setattr(sd, "_buzz_sleep", lambda secs: sleeps.append(secs))

    err = sd._deliver_result(target.job, "hello standalone buzz", adapters=None, loop=None)
    assert len(standalone_attempts) == 1
    assert sleeps == []
    assert err is not None and "BUZZ_PRIVATE_KEY" in err
