"""Tests for A2A pre-POST fallback_urls endpoint failover and card-signature interplay."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import urllib.error

import pytest

from plugins.platforms.a2a import card_signature as cs
from plugins.platforms.a2a import protocol, security, tools
from tests.plugins.test_a2a_plugin import _free_port, _make_live_adapter


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sign_card(card: dict, *, kid: str = "trusted-peer") -> tuple[dict, dict, dict]:
    from cryptography.hazmat.primitives.asymmetric import ec
    from jwt import algorithms

    algo = algorithms.get_default_algorithms()["ES256"]
    legit_priv = ec.generate_private_key(ec.SECP256R1())
    attacker_priv = ec.generate_private_key(ec.SECP256R1())
    public_jwk = json.loads(algo.to_jwk(legit_priv.public_key()))
    public_jwk["kid"] = kid

    def _make_signed(priv_key) -> dict:
        protected_b64 = _b64(json.dumps({"alg": "ES256", "kid": kid}, separators=(",", ":")).encode("utf-8"))
        signing_input = (protected_b64 + "." + _b64(cs.canonicalize(card))).encode("ascii")
        sig = algo.sign(signing_input, priv_key)
        return {**card, "signatures": [{"protected": protected_b64, "signature": _b64(sig)}]}

    return _make_signed(legit_priv), _make_signed(attacker_priv), public_jwk


class TestPrePostFallbackUrlsFailover:
    def test_fallback_url_normalization_and_candidate_dedup_order(self):
        assert tools._normalize_fallback_urls(None) == []
        assert tools._normalize_fallback_urls("") == []
        assert tools._normalize_fallback_urls("http://10.8.0.5:9900") == []
        assert tools._normalize_fallback_urls(123) == []
        assert tools._normalize_fallback_urls({"url": "http://10.8.0.5:9900"}) == []
        assert tools._normalize_fallback_urls(
            ("  http://10.8.0.5:9900  ", "", "   ", None, 99, "http://10.8.0.5:9900/", "http://10.8.0.10:9900")
        ) == ["http://10.8.0.5:9900", "http://10.8.0.10:9900"]

        peer = {
            "url": "http://192.168.100.140:9900",
            "fallback_urls": [
                "http://192.168.100.140:9900/",
                "http://10.8.0.5:9900",
                "http://10.8.0.5:9900/",
                "http://10.8.0.99:9900",
            ],
        }
        assert tools._candidate_urls(peer) == [
            "http://192.168.100.140:9900",
            "http://10.8.0.5:9900",
            "http://10.8.0.99:9900",
        ]
        assert tools._candidate_urls({"url": "http://single:9900"}) == ["http://single:9900"]
        assert tools._candidate_urls({"url": "", "fallback_urls": ["http://10.8.0.5:9900"]}) == [
            "http://10.8.0.5:9900"
        ]

    @pytest.mark.parametrize(
        "transport_exc",
        [
            urllib.error.URLError("connection refused"),
            TimeoutError("connect timed out"),
            OSError("network unreachable"),
        ],
    )
    def test_fallback_transport_errors_fail_over_to_vpn_before_single_post(
        self, monkeypatch, tmp_path, transport_exc
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(
            tools,
            "_load_config",
            lambda: {
                "a2a_agents": {
                    "asus-vb": {
                        "url": "http://192.168.100.140:9900",
                        "fallback_urls": ["http://10.8.0.5:9900"],
                        "auth": {"type": "bearer", "token": "tok-asus-vpn"},
                        "timeout": 300,
                    }
                }
            },
        )
        get_calls = []
        post_calls = []
        audit_calls = []
        persist_calls = []

        orig_audit = security.audit
        orig_persist = protocol.persist_message

        def spy_audit(direction, peer_name, task_id, text):
            audit_calls.append((direction, peer_name, task_id))
            return orig_audit(direction, peer_name, task_id, text)

        def spy_persist(ctx_id, role, text, task_id="", input_id=""):
            persist_calls.append((ctx_id, role))
            return orig_persist(ctx_id, role, text, task_id, input_id)

        def fake_get(url, headers, timeout):
            get_calls.append((url, timeout, dict(headers)))
            if url.startswith("http://192.168.100.140:9900"):
                raise transport_exc
            return protocol.build_agent_card(
                name="asus-vb",
                url="http://10.8.0.5:9900/",
                description="vpn peer",
            )

        def fake_post(url, body, headers, timeout):
            post_calls.append((url, timeout, dict(headers)))
            ctx = body["params"]["message"]["contextId"]
            return protocol.jsonrpc_result(
                body["id"],
                protocol.build_task("task-vpn-1", ctx, protocol.STATE_COMPLETED, "vpn reply ok"),
            )

        monkeypatch.setattr(security, "audit", spy_audit)
        monkeypatch.setattr(protocol, "persist_message", spy_persist)
        monkeypatch.setattr(tools, "_http_get_json", fake_get)
        monkeypatch.setattr(tools, "_http_post_json", fake_post)

        out = tools.a2a_call({"agent": "asus-vb", "message": "status check"})
        assert "vpn reply ok" in out
        assert [u for u, _, _ in get_calls] == [
            "http://192.168.100.140:9900/.well-known/agent-card.json",
            "http://10.8.0.5:9900/.well-known/agent-card.json",
        ]
        assert all(t <= tools._FAILOVER_PROBE_TIMEOUT for _, t, _ in get_calls)
        assert len(post_calls) == 1
        assert post_calls[0][0] == "http://10.8.0.5:9900/"
        assert post_calls[0][1] == 300
        assert len(audit_calls) == 1
        assert [role for _, role in persist_calls] == ["user", "agent"]

    def test_fallback_pins_origin_when_agent_card_advertises_dead_lan_public_url(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        lan_card = protocol.build_agent_card(
            name="Agent4070-Researcher",
            url="http://192.168.100.130:9900/researcher/",
            description="researcher",
            tenant="researcher",
        )
        assert (
            tools._rpc_url("http://10.8.0.30:9900", lan_card, pin_origin=False)
            == "http://192.168.100.130:9900/researcher/"
        )
        assert (
            tools._rpc_url("http://10.8.0.30:9900", lan_card, pin_origin=True)
            == "http://10.8.0.30:9900/researcher/"
        )

        def fake_get(url, headers, timeout):
            if "192.168.100.130" in url:
                raise urllib.error.URLError("LAN unreachable")
            return lan_card

        posted = {}

        def fake_post(url, body, headers, timeout):
            posted["url"] = url
            posted["body"] = body
            return protocol.jsonrpc_result(
                body["id"],
                protocol.build_task("t-pin", "ctx-pin", protocol.STATE_COMPLETED, "pinned ok"),
            )

        monkeypatch.setattr(tools, "_http_get_json", fake_get)
        monkeypatch.setattr(tools, "_http_post_json", fake_post)

        reply, _ctx, _state = tools._send_task(
            "agent4070",
            {
                "url": "http://192.168.100.130:9900/researcher",
                "fallback_urls": ["http://10.8.0.30:9900/researcher"],
                "auth": {"type": "bearer", "token": "tok-pin"},
                "timeout": 60,
            },
            "recon query",
            "ctx-pin",
        )
        assert reply == "pinned ok"
        assert posted["url"] == "http://10.8.0.30:9900/researcher/"
        assert posted["body"]["params"]["tenant"] == "researcher"

    def test_rpc_url_pin_origin_preserves_fallback_subpath_and_handles_relative_target(self):
        root_card = protocol.build_agent_card(
            name="proxy-peer", url="http://127.0.0.1:9900/", description="proxied"
        )
        assert (
            tools._rpc_url("https://vpn.example/hermes-a", root_card, pin_origin=True)
            == "https://vpn.example/hermes-a"
        )
        relative_card = {"name": "rel-peer", "url": "rpc"}
        assert (
            tools._rpc_url("http://10.8.0.30:9900/researcher", relative_card, pin_origin=True)
            == "http://10.8.0.30:9900/researcher/rpc"
        )

    def test_fallback_only_peer_with_empty_primary_url_succeeds_via_a2a_call(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(
            tools,
            "_load_config",
            lambda: {
                "a2a_agents": {
                    "vpn-only": {
                        "url": "",
                        "fallback_urls": ["http://10.8.0.5:9900"],
                        "timeout": 30,
                    }
                }
            },
        )
        monkeypatch.setattr(
            tools,
            "_http_get_json",
            lambda url, headers, timeout: protocol.build_agent_card(
                name="vpn-only", url="http://10.8.0.5:9900/", description="vpn"
            ),
        )
        monkeypatch.setattr(
            tools,
            "_http_post_json",
            lambda url, body, headers, timeout: protocol.jsonrpc_result(
                body["id"],
                protocol.build_task("t-fb-only", "ctx-fb-only", protocol.STATE_COMPLETED, "fallback-only ok"),
            ),
        )
        out = tools.a2a_call({"agent": "vpn-only", "message": "ping"})
        assert "fallback-only ok" in out

    @pytest.mark.parametrize("status_code", [401, 403, 429])
    def test_fallback_http_401_403_429_fail_fast_without_probing_fallbacks_or_posting(
        self, monkeypatch, tmp_path, status_code
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        secret_tok = "ultra-secret-bearer-token-do-not-leak-777"
        monkeypatch.setattr(
            tools,
            "_load_config",
            lambda: {
                "a2a_agents": {
                    "intel_nuc": {
                        "url": "http://192.168.100.110:9900",
                        "fallback_urls": ["http://10.8.0.10:9900"],
                        "auth": {"type": "bearer", "token": secret_tok},
                        "timeout": 60,
                    }
                }
            },
        )
        get_urls = []
        post_calls = []

        def fake_get(url, headers, timeout):
            get_urls.append(url)
            raise urllib.error.HTTPError(url, status_code, "rejected", {}, None)

        def fake_post(url, body, headers, timeout):
            post_calls.append(url)
            raise AssertionError("POST must never run after HTTP 401/403/429")

        monkeypatch.setattr(tools, "_http_get_json", fake_get)
        monkeypatch.setattr(tools, "_http_post_json", fake_post)

        out = tools.a2a_call({"agent": "intel_nuc", "message": "hello"})
        assert f"HTTP {status_code}" in out
        assert secret_tok not in out
        assert get_urls == ["http://192.168.100.110:9900/.well-known/agent-card.json"]
        assert post_calls == []
        assert not (tmp_path / "a2a_audit.jsonl").exists()
        assert protocol.list_conversations() == []

    @pytest.mark.parametrize(
        "post_exc",
        [
            TimeoutError("read timed out during LLM turn"),
            urllib.error.URLError("connection reset by peer after SendMessage"),
            urllib.error.HTTPError("http://192.168.100.140:9900/", 502, "bad gateway", {}, None),
        ],
    )
    def test_fallback_zero_double_submit_when_post_fails_after_endpoint_selection(
        self, monkeypatch, tmp_path, post_exc
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(
            tools,
            "_load_config",
            lambda: {
                "a2a_agents": {
                    "hp_15s": {
                        "url": "http://192.168.100.165:9900",
                        "fallback_urls": ["http://10.8.0.15:9900", "http://10.8.0.16:9900"],
                        "timeout": 30,
                    }
                }
            },
        )
        get_urls = []
        post_urls = []

        def fake_get(url, headers, timeout):
            get_urls.append(url)
            return protocol.build_agent_card(
                name="hp_15s", url="http://192.168.100.165:9900/", description="laptop"
            )

        def fake_post(url, body, headers, timeout):
            post_urls.append(url)
            raise post_exc

        monkeypatch.setattr(tools, "_http_get_json", fake_get)
        monkeypatch.setattr(tools, "_http_post_json", fake_post)

        out = tools.a2a_call({"agent": "hp_15s", "message": "expensive side-effecting turn"})
        assert out.startswith("Error:")
        assert get_urls == ["http://192.168.100.165:9900/.well-known/agent-card.json"]
        assert post_urls == ["http://192.168.100.165:9900/"]

    def test_fallback_all_candidates_unreachable_fails_before_audit_persist_or_post_without_token_leak(
        self, monkeypatch, tmp_path, caplog
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        secret_tok = "opaque-custom-bearer-secret-918273645"
        monkeypatch.setattr(
            tools,
            "_load_config",
            lambda: {
                "a2a_agents": {
                    "asus-vb": {
                        "url": "http://192.168.100.140:9900",
                        "fallback_urls": ["http://10.8.0.5:9900", "http://10.8.0.6:9900"],
                        "auth": {"type": "bearer", "token": secret_tok},
                        "timeout": 45,
                    }
                }
            },
        )
        get_urls = []
        post_calls = []
        before_outbound = protocol.metrics.outbound_total

        def fake_get(url, headers, timeout):
            get_urls.append(url)
            raise urllib.error.URLError(f"connect failed (hdr={secret_tok})")

        def fake_post(url, body, headers, timeout):
            post_calls.append(url)
            raise AssertionError("POST must never execute when all candidates fail")

        monkeypatch.setattr(tools, "_http_get_json", fake_get)
        monkeypatch.setattr(tools, "_http_post_json", fake_post)

        with caplog.at_level(logging.WARNING, logger=tools.logger.name):
            out = tools.a2a_call({"agent": "asus-vb", "message": "ping"})

        assert out.startswith("Error: call to 'asus-vb' failed")
        assert secret_tok not in out
        for rec in caplog.records:
            assert secret_tok not in rec.getMessage()
        assert get_urls == [
            "http://192.168.100.140:9900/.well-known/agent-card.json",
            "http://10.8.0.5:9900/.well-known/agent-card.json",
            "http://10.8.0.6:9900/.well-known/agent-card.json",
        ]
        assert post_calls == []
        assert protocol.metrics.outbound_total == before_outbound
        assert not (tmp_path / "a2a_audit.jsonl").exists()
        assert protocol.list_conversations() == []

    def test_fallback_single_url_peer_preserves_best_effort_card_fetch_and_still_fails_fast_on_auth(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))

        post_count = 0

        def fake_get_404(url, headers, timeout):
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)

        def fake_post_ok(url, body, headers, timeout):
            nonlocal post_count
            post_count += 1
            return protocol.jsonrpc_result(
                body["id"],
                protocol.build_task("t-single", "ctx-single", protocol.STATE_COMPLETED, "single ok"),
            )

        monkeypatch.setattr(tools, "_http_get_json", fake_get_404)
        monkeypatch.setattr(tools, "_http_post_json", fake_post_ok)
        reply, _, _ = tools._send_task("legacy-peer", {"url": "http://legacy.example:9900"}, "hi", "ctx-single")
        assert reply == "single ok"
        assert post_count == 1

        monkeypatch.setattr(
            tools, "_http_get_json", lambda url, h, t: (_ for _ in ()).throw(urllib.error.URLError("no card"))
        )
        reply2, _, _ = tools._send_task("legacy-peer", {"url": "http://legacy.example:9900"}, "hi", "ctx-single")
        assert reply2 == "single ok"
        assert post_count == 2

        monkeypatch.setattr(
            tools,
            "_http_get_json",
            lambda url, h, t: (_ for _ in ()).throw(urllib.error.HTTPError(url, 401, "unauthorized", {}, None)),
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            tools._send_task("legacy-peer", {"url": "http://legacy.example:9900"}, "hi", "ctx-single")
        assert exc_info.value.code == 401
        assert post_count == 2

    def test_fallback_live_loopback_multi_rung_failover_end_to_end(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.delenv("A2A_BEARER_TOKEN", raising=False)
        monkeypatch.delenv("A2A_PEER_TOKENS", raising=False)

        dead_port = _free_port()
        dead_lan_url = f"http://127.0.0.1:{dead_port}"
        monkeypatch.setenv("A2A_PUBLIC_URL", dead_lan_url + "/")
        adapter, live_vpn_url = _make_live_adapter(monkeypatch)

        monkeypatch.setattr(
            tools,
            "_load_config",
            lambda: {
                "a2a_agents": {
                    "mobile-peer": {
                        "url": dead_lan_url,
                        "fallback_urls": [live_vpn_url],
                        "timeout": 15,
                    }
                }
            },
        )

        async def run():
            assert await adapter.connect() is True
            try:
                out = await asyncio.to_thread(
                    tools.a2a_call,
                    {"agent": "mobile-peer", "message": "live failover probe"},
                )
                assert "ECHO:" in out
                assert "live failover probe" in out
            finally:
                await adapter.disconnect()

        asyncio.run(run())

    def test_fallback_select_reachable_endpoint_direct_seam(self, monkeypatch):
        vpn_card = protocol.build_agent_card(
            name="vpn-node", url="http://10.8.0.5:9900/", description="vpn"
        )

        def fake_fetch(url, headers, timeout):
            if url == "http://192.168.100.140:9900":
                raise urllib.error.URLError("ECONNREFUSED")
            return vpn_card

        monkeypatch.setattr(tools, "_fetch_card", fake_fetch)
        active_url, card, used_fallback = tools._select_reachable_endpoint(
            "asus-vb",
            ["http://192.168.100.140:9900", "http://10.8.0.5:9900"],
            {},
            5,
        )
        assert active_url == "http://10.8.0.5:9900"
        assert card == vpn_card
        assert used_fallback is True

        primary_url, primary_card, primary_fb = tools._select_reachable_endpoint(
            "asus-vb",
            ["http://10.8.0.5:9900", "http://10.8.0.6:9900"],
            {},
            5,
        )
        assert primary_url == "http://10.8.0.5:9900"
        assert primary_card == vpn_card
        assert primary_fb is False

    def test_fallback_a2a_list_displays_fallback_urls_without_leaking_tokens(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        secret_tok = "SUPER_SECRET_A2A_LIST_BEARER_TOKEN_999"
        monkeypatch.setattr(
            tools,
            "_load_config",
            lambda: {
                "a2a_agents": {
                    "asus-vb": {
                        "url": "http://192.168.100.140:9900",
                        "fallback_urls": ["http://10.8.0.5:9900", "http://10.8.0.6:9900"],
                        "auth": {"type": "bearer", "token": secret_tok},
                        "capabilities": ["execution", "remote_worker"],
                    },
                    "local-peer": {
                        "url": "http://127.0.0.1:9901",
                        "auth": {"type": "bearer", "token": secret_tok},
                    },
                }
            },
        )
        out = tools.a2a_list({})
        assert "asus-vb: http://192.168.100.140:9900 (auth: bearer)" in out
        assert "fallbacks: http://10.8.0.5:9900, http://10.8.0.6:9900" in out
        assert "caps: execution, remote_worker" in out
        assert secret_tok not in out
        local_line = next(line for line in out.splitlines() if "local-peer:" in line)
        assert "fallbacks:" not in local_line

    def test_fallback_env_token_readonly_expansion_and_unexpanded_401_fail_fast(
        self, monkeypatch, tmp_path
    ):
        cfg_file = tmp_path / "config.yaml"
        raw_yaml = (
            "a2a_agents:\n"
            "  asus-vb:\n"
            "    url: http://192.168.100.140:9900\n"
            "    fallback_urls:\n"
            "      - http://10.8.0.5:9900\n"
            "    auth:\n"
            "      type: bearer\n"
            "      token: ${A2A_TOKEN_4070_TO_ASUS_VB}\n"
            "    timeout: 30\n"
        )
        cfg_file.write_text(raw_yaml, encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))

        expanded_secret = "expanded-live-token-value-112233"
        monkeypatch.setenv("A2A_TOKEN_4070_TO_ASUS_VB", expanded_secret)

        seen_auth = []

        def fake_get_expanded(url, headers, timeout):
            seen_auth.append((url, headers.get("Authorization")))
            if "192.168.100.140" in url:
                raise urllib.error.URLError("LAN down")
            return protocol.build_agent_card(
                name="asus-vb", url="http://10.8.0.5:9900/", description="vpn"
            )

        def fake_post_expanded(url, body, headers, timeout):
            assert headers.get("Authorization") == f"Bearer {expanded_secret}"
            return protocol.jsonrpc_result(
                body["id"],
                protocol.build_task("t-env", "ctx-env", protocol.STATE_COMPLETED, "env expanded ok"),
            )

        monkeypatch.setattr(tools, "_http_get_json", fake_get_expanded)
        monkeypatch.setattr(tools, "_http_post_json", fake_post_expanded)

        out_ok = tools.a2a_call({"agent": "asus-vb", "message": "check env expansion"})
        assert "env expanded ok" in out_ok
        assert seen_auth == [
            ("http://192.168.100.140:9900/.well-known/agent-card.json", f"Bearer {expanded_secret}"),
            ("http://10.8.0.5:9900/.well-known/agent-card.json", f"Bearer {expanded_secret}"),
        ]
        disk_after = cfg_file.read_text(encoding="utf-8-sig")
        assert "${A2A_TOKEN_4070_TO_ASUS_VB}" in disk_after
        assert expanded_secret not in disk_after

        monkeypatch.delenv("A2A_TOKEN_4070_TO_ASUS_VB", raising=False)
        unexpanded_gets = []
        unexpanded_posts = []

        def fake_get_401(url, headers, timeout):
            unexpanded_gets.append((url, headers.get("Authorization")))
            raise urllib.error.HTTPError(url, 401, "unauthorized", {}, None)

        def fake_post_never(url, body, headers, timeout):
            unexpanded_posts.append(url)
            raise AssertionError("POST must not run on 401")

        monkeypatch.setattr(tools, "_http_get_json", fake_get_401)
        monkeypatch.setattr(tools, "_http_post_json", fake_post_never)

        out_401 = tools.a2a_call({"agent": "asus-vb", "message": "check missing env"})
        assert "HTTP 401" in out_401
        assert len(unexpanded_gets) == 1
        assert unexpanded_gets[0][0] == "http://192.168.100.140:9900/.well-known/agent-card.json"
        assert unexpanded_gets[0][1] == "Bearer ${A2A_TOKEN_4070_TO_ASUS_VB}"
        assert unexpanded_posts == []


class TestFailoverCardSignatureVerification:
    def test_fallback_fails_over_to_signed_vpn_card_and_pins_origin_under_trusted_signers(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        base_card = protocol.build_agent_card(
            name="Agent4070-Researcher",
            url="http://192.168.100.130:9900/researcher/",
            description="signed peer",
            tenant="researcher",
        )
        signed_card, _forged, public_jwk = _sign_card(base_card)
        settings = {
            "A2A_TRUSTED_SIGNERS": json.dumps({"keys": [public_jwk]}),
            "A2A_REQUIRE_CARD_SIGNATURE": "true",
        }
        monkeypatch.setattr(security, "_startup_env", lambda name: settings.get(name, ""))

        def fake_get(url, headers, timeout):
            if "192.168.100.130" in url:
                raise urllib.error.URLError("LAN down")
            return signed_card

        posted = []

        def fake_post(url, body, headers, timeout):
            posted.append(url)
            return protocol.jsonrpc_result(
                body["id"],
                protocol.build_task("t-sig", "ctx-sig", protocol.STATE_COMPLETED, "signed vpn ok"),
            )

        monkeypatch.setattr(tools, "_http_get_json", fake_get)
        monkeypatch.setattr(tools, "_http_post_json", fake_post)

        reply, _, _ = tools._send_task(
            "agent4070",
            {
                "url": "http://192.168.100.130:9900/researcher",
                "fallback_urls": ["http://10.8.0.30:9900/researcher"],
                "timeout": 30,
            },
            "hello signed",
            "ctx-sig",
        )
        assert reply == "signed vpn ok"
        assert posted == ["http://10.8.0.30:9900/researcher/"]

    def test_fallback_refuses_forged_card_on_primary_without_probing_fallback_or_posting(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        base_card = protocol.build_agent_card(
            name="asus-vb", url="http://192.168.100.140:9900/", description="peer"
        )
        _signed, forged_card, public_jwk = _sign_card(base_card)
        settings = {"A2A_TRUSTED_SIGNERS": json.dumps({"keys": [public_jwk]})}
        monkeypatch.setattr(security, "_startup_env", lambda name: settings.get(name, ""))

        probed = []
        posted = []

        def fake_get(url, headers, timeout):
            probed.append(url)
            return forged_card

        def fake_post(url, body, headers, timeout):
            posted.append(url)
            return {"result": {}}

        monkeypatch.setattr(tools, "_http_get_json", fake_get)
        monkeypatch.setattr(tools, "_http_post_json", fake_post)

        with pytest.raises(ValueError, match="Agent Card rejected: no signature verified"):
            tools._send_task(
                "asus-vb",
                {
                    "url": "http://192.168.100.140:9900",
                    "fallback_urls": ["http://10.8.0.5:9900"],
                    "timeout": 30,
                },
                "hello",
                "",
            )
        assert probed == ["http://192.168.100.140:9900/.well-known/agent-card.json"]
        assert posted == []

    def test_fallback_refuses_forged_card_on_fallback_without_posting(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        base_card = protocol.build_agent_card(
            name="asus-vb", url="http://10.8.0.5:9900/", description="peer"
        )
        _signed, forged_card, public_jwk = _sign_card(base_card)
        settings = {"A2A_TRUSTED_SIGNERS": json.dumps({"keys": [public_jwk]})}
        monkeypatch.setattr(security, "_startup_env", lambda name: settings.get(name, ""))

        posted = []

        def fake_get(url, headers, timeout):
            if "192.168.100.140" in url:
                raise urllib.error.URLError("LAN down")
            return forged_card

        def fake_post(url, body, headers, timeout):
            posted.append(url)
            return {"result": {}}

        monkeypatch.setattr(tools, "_http_get_json", fake_get)
        monkeypatch.setattr(tools, "_http_post_json", fake_post)

        with pytest.raises(ValueError, match="Agent Card rejected: no signature verified"):
            tools._send_task(
                "asus-vb",
                {
                    "url": "http://192.168.100.140:9900",
                    "fallback_urls": ["http://10.8.0.5:9900"],
                    "timeout": 30,
                },
                "hello",
                "",
            )
        assert posted == []
