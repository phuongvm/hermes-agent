"""Server-side OAuth sign-in to a saved gateway and the proxy's reach hook.

Contracts: a sign-in started here hands the browser the remote's native authorize URL with a
loopback redirect to this gateway's callback, and the callback redeems the code with the PKCE
verifier only for a state this process issued (once); the tokens land in the store's token file;
an expired access token is rotated through the remote's refresh route and a 401 there drops the
sign-in; ``resolve_target`` sends exactly Desktop's credentials per auth mode. The remote here is
an HTTP stand-in that enforces the native flow's PKCE rule; the live proof drives a real gateway.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from hermes_cli import gateway_connections as store
from hermes_cli import gateway_connections_oauth as oauth
from hermes_cli import gateway_connections_reach as reach
from hermes_cli import web_server

REMOTE = "https://remote.example:8443/hermes"


class FakeRemote:
    """The remote's /api/status, /auth/native/{token,refresh} and /api/auth/ws-ticket."""

    def __init__(self):
        self.challenges: dict[str, str] = {}
        self.refresh_status = 200
        self.auth_flows = ["cookie", "native_pkce"]
        self.calls: list[tuple[str, dict]] = []
        self.serial = 0
        self.login_header: str | None = None  # a v1.1.0 remote has the login id only in the body, an older one nowhere
        self.login_body: str | None = None

    def issue_code(self, authorize_url: str) -> tuple[str, str]:
        query = {k: v[0] for k, v in parse_qs(urlparse(authorize_url).query).items()}
        code = f"code-{len(self.challenges)}"
        self.challenges[code] = query["code_challenge"]
        return code, query["state"]

    def _tokens(self, expires_in: int) -> httpx.Response:
        self.serial += 1
        body = {"access_token": f"at-{self.serial}", "refresh_token": f"rt-{self.serial}",
                "token_type": "Bearer", "expires_at": int(time.time()) + expires_in,
                "provider": "basic", "user_id": "u1"}
        if self.login_body is not None:
            body["login_id"] = self.login_body
        named = {} if self.login_header is None else {"x-hermes-login-id": self.login_header}
        return httpx.Response(200, json=body, headers=named)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/hermes")
        body = json.loads(request.content or b"{}")
        self.calls.append((path, {**dict(request.headers), **body}))
        if path == "/api/status":
            return httpx.Response(200, json={"auth_flows": list(self.auth_flows)})
        if path == "/auth/native/token":
            challenge = self.challenges.pop(body.get("code"), None)
            digest = hashlib.sha256(str(body.get("code_verifier")).encode()).digest()
            if challenge != base64.urlsafe_b64encode(digest).rstrip(b"=").decode():
                return httpx.Response(400, json={"detail": "Invalid or expired authorization code."})
            return self._tokens(3600)
        if path == "/auth/native/refresh":
            if self.refresh_status != 200:
                return httpx.Response(self.refresh_status, json={"error": "session_expired"})
            return self._tokens(3600)
        if path == "/api/auth/ws-ticket":
            return httpx.Response(200, json={"ticket": "tk-1"})
        return httpx.Response(404)


@pytest.fixture
def remote(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    fake = FakeRemote()
    monkeypatch.setattr(oauth, "_client", lambda: httpx.Client(transport=httpx.MockTransport(fake.handle)))
    monkeypatch.setattr(oauth, "_flights", {})
    monkeypatch.setattr(oauth, "_completed", {}, raising=False)
    return fake


def _save(**fields) -> str:
    connection, _registry = store.save_connection({"kind": "remote", "label": fields.pop("label", "Remote"),
                                                   "url": REMOTE, **fields})
    return connection["id"]


def _sign_in(remote: FakeRemote, connection_id: str) -> dict:
    started = oauth.start_sign_in(connection_id, bound_host="127.0.0.1", bound_port=9120)
    code, state = remote.issue_code(started["authorizeUrl"])
    return oauth.complete_sign_in(code=code, state=state)


def test_a_sign_in_redirects_to_this_gateway_and_stores_the_tokens_for_the_connection(remote):
    cid = _save(authMode="oauth", headers={"CF-Access-Client-Id": "cf-id"})
    started = oauth.start_sign_in(cid, bound_host="0.0.0.0", bound_port=9120)
    authorize = urlparse(started["authorizeUrl"])
    query = {k: v[0] for k, v in parse_qs(authorize.query).items()}
    assert f"{authorize.scheme}://{authorize.netloc}{authorize.path}" == f"{REMOTE}/auth/native/authorize"
    assert query["redirect_uri"] == "http://127.0.0.1:9120/webapp/gateway-connections/oauth/callback"
    assert query["code_challenge_method"] == "S256"
    # A second start while one is open hands back the same flight (one PKCE cookie per browser).
    assert oauth.start_sign_in(cid, bound_host="0.0.0.0", bound_port=9120) == started

    code, state = remote.issue_code(started["authorizeUrl"])
    assert oauth.complete_sign_in(code=code, state=state)["connectionId"] == cid
    tokens = json.loads(store.tokens_path().read_text())["tokens"][cid]
    assert tokens["accessToken"] == "at-1" and tokens["refreshToken"] == "rt-1"
    token_call = next(h for p, h in remote.calls if p == "/auth/native/token")
    assert token_call["cf-access-client-id"] == "cf-id"
    assert oauth.sign_in_status(cid)["signedIn"] is True


def test_reauthentication_stays_pending_through_exchange_and_only_marks_success_after_storage(remote, monkeypatch):
    cid = _save(authMode="oauth")
    _sign_in(remote, cid)

    def start():
        return oauth.start_sign_in(cid, bound_host="127.0.0.1", bound_port=9120)

    failed = start()
    _, state = remote.issue_code(failed["authorizeUrl"])
    with pytest.raises(oauth.OAuthSignInError):
        oauth.complete_sign_in(code="", state=state, error="denied")
    status = oauth.sign_in_status(cid)
    assert status["signedIn"] and not status["pending"]
    assert failed["attemptId"] not in status["completedAttemptIds"]

    retry = start()
    code, state = remote.issue_code(retry["authorizeUrl"])
    write = oauth._store_tokens

    def check_pending(*args):
        pending = oauth.sign_in_status(cid)
        assert pending["pending"] and pending["pendingAttemptIds"] == [retry["attemptId"]]
        write(*args)

    monkeypatch.setattr(oauth, "_store_tokens", check_pending)
    oauth.complete_sign_in(code=code, state=state)
    status = oauth.sign_in_status(cid)
    assert not status["pending"] and retry["attemptId"] in status["completedAttemptIds"]


def test_two_successes_before_the_next_poll_are_both_visible_until_expiry(remote, monkeypatch):
    cid = _save(authMode="oauth")
    attempts = [oauth.start_sign_in(cid, bound_host="127.0.0.1", bound_port=port) for port in (9120, 9121)]
    for attempt in attempts:
        code, state = remote.issue_code(attempt["authorizeUrl"])
        oauth.complete_sign_in(code=code, state=state)
    status = oauth.sign_in_status(cid)
    assert status["completedAttemptIds"] == [a["attemptId"] for a in attempts]
    monkeypatch.setattr(oauth.time, "time", lambda: attempts[-1]["expiresAt"] + 1)
    assert oauth.sign_in_status(cid)["completedAttemptIds"] == []


def test_the_callback_refuses_a_state_it_did_not_issue_and_a_replay(remote):
    cid = _save(authMode="oauth")
    started = oauth.start_sign_in(cid, bound_host="127.0.0.1", bound_port=9120)
    code, state = remote.issue_code(started["authorizeUrl"])
    with pytest.raises(oauth.OAuthSignInError):
        oauth.complete_sign_in(code=code, state="forged")
    oauth.complete_sign_in(code=code, state=state)
    with pytest.raises(oauth.OAuthSignInError):
        oauth.complete_sign_in(code=code, state=state)
    assert sum(1 for p, _ in remote.calls if p == "/auth/native/token") == 1


def test_a_pasted_redirect_completes_the_same_flight(remote):
    cid = _save(authMode="oauth")
    started = oauth.start_sign_in(cid, bound_host="127.0.0.1", bound_port=9120)
    code, state = remote.issue_code(started["authorizeUrl"])
    pasted = f"http://127.0.0.1:9120/webapp/gateway-connections/oauth/callback?code={code}&state={state}"
    assert oauth.complete_from_url(pasted)["connectionId"] == cid
    with pytest.raises(oauth.OAuthSignInError):
        oauth.complete_from_url(f"https://evil.example/other?code={code}&state={state}")


def test_shared_legacy_renewals_keep_desktops_original_login_key(remote):
    cid = _save(authMode="oauth")
    _sign_in(remote, cid)
    renewed = store.read_tokens(cid)
    assert renewed
    expected = hashlib.sha256(renewed["accessToken"].encode()).hexdigest()
    for _ in range(2):
        previous = renewed["accessToken"]
        reach.resolve_target(cid, rejected_token=previous)
        renewed = store.read_tokens(cid)
        assert renewed and renewed["accessToken"] != previous
        assert renewed.get("legacyKey") == expected
        assert "loginId" not in renewed


@pytest.mark.parametrize("named, kept", [(None, "native:a"), ("native:b", "native:b")])
def test_a_renewal_keeps_the_login_id_unless_the_reply_names_another(remote, named, kept):
    """A proxy can drop the header; the renewed login is still the one Desktop shares and signs out of."""
    remote.login_header = "native:a"
    cid = _save(authMode="oauth")
    _sign_in(remote, cid)
    remote.login_header = named
    for _ in range(2):
        previous = store.read_tokens(cid)["accessToken"]
        reach.resolve_target(cid, rejected_token=previous)
        renewed = store.read_tokens(cid)
        assert renewed["accessToken"] != previous
        assert (renewed.get("loginId"), renewed.get("legacyKey")) == (kept, None)


def test_a_sign_in_during_a_renewal_keeps_its_own_login_id(remote, monkeypatch):
    remote.login_header = "native:a"
    cid = _save(authMode="oauth")
    _sign_in(remote, cid)
    old = store.read_tokens(cid)
    newer = {**old, "accessToken": "at-newer", "loginId": "native:b"}
    post = oauth._post_json

    def signed_in_again_meanwhile(*args):
        remote.login_header = None
        reply = post(*args)
        store.write_tokens(cid, newer)
        return reply

    monkeypatch.setattr(oauth, "_post_json", signed_in_again_meanwhile)
    assert oauth.ensure_access_token(cid, rejected_token=old["accessToken"]).access_token == "at-newer"
    assert store.read_tokens(cid)["loginId"] == "native:b"


@pytest.mark.parametrize("header, body, kept", [
    ("native:h", None, "native:h"), (None, "native:b", "native:b"), (None, None, None),
    ("native:h", "native:b", "native:h"), ("", "native:b", "native:b")])
def test_sign_in_and_renewal_each_keep_the_login_id_the_remote_names(remote, header, body, kept):
    remote.login_header, remote.login_body = header, body
    cid = _save(authMode="oauth")
    _sign_in(remote, cid)
    signed_in = store.read_tokens(cid)
    reach.resolve_target(cid, rejected_token=signed_in["accessToken"])
    renewed = store.read_tokens(cid)
    assert renewed["accessToken"] != signed_in["accessToken"]
    assert (signed_in.get("loginId"), renewed.get("loginId")) == (kept, kept)


def test_an_expiring_access_token_is_rotated_and_a_rejected_refresh_drops_the_sign_in(remote):
    cid = _save(authMode="oauth")
    _sign_in(remote, cid)
    assert reach.resolve_target(cid) == (REMOTE, {"Authorization": "Bearer at-1"})

    stored = store.read_tokens(cid)
    store.write_tokens(cid, {**stored, "expiresAt": int(time.time()) + 10})
    assert reach.resolve_target(cid)[1]["Authorization"] == "Bearer at-2"
    assert store.read_tokens(cid)["refreshToken"] == "rt-2"
    # The remote answered 401 to the current token: one forced rotation.
    assert reach.resolve_target(cid, rejected_token="at-2")[1]["Authorization"] == "Bearer at-3"

    remote.refresh_status = 503
    with pytest.raises(oauth.OAuthSignInError):
        reach.resolve_target(cid, rejected_token="at-3")
    assert store.read_tokens(cid)["accessToken"] == "at-3"  # kept through an outage
    remote.refresh_status = 401
    with pytest.raises(oauth.NotSignedIn):
        reach.resolve_target(cid, rejected_token="at-3")
    assert store.read_tokens(cid) is None


def test_token_mode_sends_the_session_token_header_and_the_entry_headers(remote):
    cid = _save(token="secret-token", headers={"CF-Access-Client-Secret": "cf-secret"})
    assert reach.resolve_target(cid) == (
        REMOTE, {"CF-Access-Client-Secret": "cf-secret", "X-Hermes-Session-Token": "secret-token"})
    assert reach.mint_ws_ticket(cid) is None
    with pytest.raises(store.ConnectionStoreError):
        reach.resolve_target("local")


def test_an_oauth_socket_ticket_is_minted_with_the_bearer(remote, monkeypatch):
    cid = _save(authMode="oauth")
    _sign_in(remote, cid)
    monkeypatch.setattr(reach, "_post_ticket", lambda base, headers: oauth._client().post(
        f"{base}/api/auth/ws-ticket", headers=headers))
    assert reach.mint_ws_ticket(cid) == "tk-1"
    ticket_call = next(h for p, h in remote.calls if p == "/api/auth/ws-ticket")
    assert ticket_call["authorization"] == "Bearer at-1"


def test_failed_oauth_callback_keeps_exception_details_off_the_page(monkeypatch):
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web_server.app.state, "ui_surface", "webapp", raising=False)

    def fail(**kwargs):
        raise oauth.OAuthSignInError("internal diagnostic marker")

    monkeypatch.setattr(oauth, "complete_sign_in", fail)
    page = TestClient(web_server.app).get(oauth.CALLBACK_PATH)
    assert page.status_code == 400
    assert "Sign-in failed" in page.text
    assert "try signing in again" in page.text
    assert "internal diagnostic marker" not in page.text


def test_the_routes_serve_only_the_webapp_and_the_callback_never_shows_a_token(remote, monkeypatch):
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web_server.app.state, "ui_surface", "webapp", raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_port", 9120, raising=False)
    client = TestClient(web_server.app, raise_server_exceptions=False)
    cid = _save(authMode="oauth")
    assert client.post(f"/api/gateway-connections/{cid}/oauth/start").status_code == 401
    client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    started = client.post(f"/api/gateway-connections/{cid}/oauth/start").json()
    code, state = remote.issue_code(started["authorizeUrl"])

    page = client.get(f"/webapp/gateway-connections/oauth/callback?code={code}&state={state}")
    assert page.status_code == 200 and "at-1" not in page.text and "rt-1" not in page.text
    status = client.get(f"/api/gateway-connections/{cid}/oauth").json()
    assert status["signedIn"] is True and "accessToken" not in json.dumps(status)
    assert client.delete(f"/api/gateway-connections/{cid}/oauth").json() == {"ok": True}
    assert store.read_tokens(cid) is None

    monkeypatch.setattr(web_server.app.state, "ui_surface", "gateway", raising=False)
    assert client.get(f"/api/gateway-connections/{cid}/oauth").status_code == 404


def test_public_https_webapp_negotiates_public_redirect_and_dedupes_single_flight(remote, monkeypatch):
    remote.auth_flows = ["cookie", "native_pkce", "native_pkce_public_redirect"]
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web_server.app.state, "ui_surface", "webapp", raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_host", "127.0.0.1", raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_port", 9120, raising=False)
    monkeypatch.setattr(
        web_server.app.state,
        "listener_public_url",
        "https://agent4070-web.ptdev.vip",
        raising=False,
    )
    client = TestClient(
        web_server.app,
        base_url="http://127.0.0.1:9120",
        raise_server_exceptions=False,
        headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN},
    )
    cid = _save(authMode="oauth")
    started = client.post(f"/api/gateway-connections/{cid}/oauth/start").json()
    expected_cb = "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback"
    assert started["redirectUri"] == expected_cb
    query = {k: v[0] for k, v in parse_qs(urlparse(started["authorizeUrl"]).query).items()}
    assert query["redirect_uri"] == expected_cb
    assert query["code_challenge_method"] == "S256"
    assert len(query["state"]) >= 32

    status_calls_after_first = sum(1 for p, _ in remote.calls if p == "/api/status")
    assert status_calls_after_first == 1

    # Calling start again while unexpired returns the same flight without extra /api/status round-trip.
    second = client.post(f"/api/gateway-connections/{cid}/oauth/start").json()
    assert second == started
    assert sum(1 for p, _ in remote.calls if p == "/api/status") == 1


def test_public_https_webapp_falls_back_to_loopback_when_remote_lacks_public_redirect_capability(
    remote, monkeypatch
):
    remote.auth_flows = ["cookie", "native_pkce"]
    cid = _save(authMode="oauth")
    started = oauth.start_sign_in(
        cid,
        bound_host="127.0.0.1",
        bound_port=9120,
        public_url="https://agent4070-web.ptdev.vip",
    )
    expected_loopback = "http://127.0.0.1:9120/webapp/gateway-connections/oauth/callback"
    assert started["redirectUri"] == expected_loopback
    query = {k: v[0] for k, v in parse_qs(urlparse(started["authorizeUrl"]).query).items()}
    assert query["redirect_uri"] == expected_loopback

    # Re-calling while fallback flight is active returns the existing flight without minting a new state.
    again = oauth.start_sign_in(
        cid,
        bound_host="127.0.0.1",
        bound_port=9120,
        public_url="https://agent4070-web.ptdev.vip",
    )
    assert again == started


@pytest.mark.parametrize(
    "non_public_url",
    [
        "",
        "http://agent4070-web.ptdev.vip",
        "https://agent4070-web.ptdev.vip/subpath",
        "https://127.0.0.1:9120",
        "https://intranet",
        "https://*.ptdev.vip",
    ],
)
def test_non_https_or_subpath_public_url_preserves_loopback_even_when_remote_supports_public_redirect(
    remote, non_public_url: str
):
    remote.auth_flows = ["cookie", "native_pkce", "native_pkce_public_redirect"]
    cid = _save(authMode="oauth")
    started = oauth.start_sign_in(
        cid,
        bound_host="::1",
        bound_port=9120,
        public_url=non_public_url,
    )
    assert started["redirectUri"] == "http://[::1]:9120/webapp/gateway-connections/oauth/callback"
    assert oauth.public_callback_redirect_uri("https://agent4070-web.ptdev.vip/") == (
        "https://agent4070-web.ptdev.vip/webapp/gateway-connections/oauth/callback"
    )


def _assert_strict_callback_csp_and_headers(response) -> str:
    import re

    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    csp = response.headers["content-security-policy"]
    m = re.fullmatch(
        r"default-src 'none'; script-src 'nonce-([A-Za-z0-9_-]+)'; style-src 'nonce-\1'; "
        r"frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        csp,
    )
    assert m is not None, csp
    nonce = m.group(1)
    assert len(nonce) >= 16
    assert f'<style nonce="{nonce}">' in response.text
    # Zero inline style="..." or inline on*="..." event handlers anywhere in HTML.
    assert not re.search(r'\sstyle\s*=', response.text, flags=re.IGNORECASE)
    assert not re.search(r'\son[a-z]+\s*=', response.text, flags=re.IGNORECASE)
    return nonce


def test_callback_200_enforces_nonce_csp_scrubs_url_and_broadcasts_secret_free_done(
    remote, monkeypatch
):
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web_server.app.state, "ui_surface", "webapp", raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_port", 9120, raising=False)
    client = TestClient(
        web_server.app,
        raise_server_exceptions=False,
        headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN},
    )
    cid = _save(authMode="oauth")
    started = client.post(f"/api/gateway-connections/{cid}/oauth/start").json()
    code, state = remote.issue_code(started["authorizeUrl"])

    res = client.get(f"/webapp/gateway-connections/oauth/callback?code={code}&state={state}")
    assert res.status_code == 200
    nonce = _assert_strict_callback_csp_and_headers(res)
    assert f'<script nonce="{nonce}">' in res.text
    assert "history.replaceState(null, '', location.pathname)" in res.text
    assert "BroadcastChannel('hermes.webapp.oauth.done')" in res.text
    assert "postMessage({ type: 'done' })" in res.text
    assert "window.close()" in res.text
    assert code not in res.text
    assert state not in res.text
    assert "at-1" not in res.text and "rt-1" not in res.text

    # Per-response nonce must rotate across requests.
    second_res = client.get("/webapp/gateway-connections/oauth/callback?code=x&state=unknown")
    second_nonce = _assert_strict_callback_csp_and_headers(second_res)
    assert second_nonce != nonce


def test_callback_400_loopback_collision_preserves_url_and_renders_copy_controls_without_reflection(
    remote, monkeypatch
):
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web_server.app.state, "ui_surface", "webapp", raising=False)
    client = TestClient(web_server.app, raise_server_exceptions=False)

    res = client.get(
        "/webapp/gateway-connections/oauth/callback"
        "?code=secret-gw-code-999&state=unknown-collision-state&error_description=<b>spoof</b>"
    )
    assert res.status_code == 400
    nonce = _assert_strict_callback_csp_and_headers(res)
    assert f'<script nonce="{nonce}">' in res.text
    assert "replaceState" not in res.text
    assert 'id="cb-url"' in res.text
    assert 'id="copy-url"' in res.text
    assert 'id="copy-status"' in res.text
    assert "window.location.href" in res.text
    assert "navigator.clipboard.writeText" in res.text
    assert "Settings" in res.text and "Gateways" in res.text
    for forbidden in (
        "secret-gw-code-999",
        "unknown-collision-state",
        "<b>spoof</b>",
        "spoof",
        REMOTE,
    ):
        assert forbidden not in res.text


def test_callback_400_never_reflects_upstream_error_description_or_internal_base_url(
    remote, monkeypatch
):
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(web_server.app.state, "ui_surface", "webapp", raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_port", 9120, raising=False)
    client = TestClient(
        web_server.app,
        raise_server_exceptions=False,
        headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN},
    )
    cid = _save(authMode="oauth")

    # 1. Upstream OAuth error with HTML/text injection attempt on an active flight.
    started1 = client.post(f"/api/gateway-connections/{cid}/oauth/start").json()
    _code1, state1 = remote.issue_code(started1["authorizeUrl"])
    err_res = client.get(
        "/webapp/gateway-connections/oauth/callback",
        params={
            "state": state1,
            "error": "access_denied",
            "error_description": "<b>injected</b> phishing message",
        },
    )
    assert err_res.status_code == 400
    _assert_strict_callback_csp_and_headers(err_res)
    assert "The remote gateway refused the sign-in" in err_res.text
    for forbidden in ("<b>injected</b>", "injected", "access_denied", state1, REMOTE, "remote.example"):
        assert forbidden not in err_res.text

    # 2. Backend token-exchange transport/status failure must not leak internal base_url or code.
    started2 = client.post(f"/api/gateway-connections/{cid}/oauth/start").json()
    _code2, state2 = remote.issue_code(started2["authorizeUrl"])
    exch_res = client.get(
        "/webapp/gateway-connections/oauth/callback",
        params={"code": "forged-bad-code-777", "state": state2},
    )
    assert exch_res.status_code == 400
    _assert_strict_callback_csp_and_headers(exch_res)
    assert "Could not finish signing in" in exch_res.text
    for forbidden in ("forged-bad-code-777", state2, REMOTE, "remote.example", "refused the sign-in code"):
        assert forbidden not in exch_res.text
