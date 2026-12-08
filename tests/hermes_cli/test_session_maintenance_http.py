"""Legacy bulk maintenance must exclude the real gateway owner reservation."""
import httpx
import pytest
from fastapi import FastAPI

from gateway.runtime_ownership import ProfileOwnership
from hermes_cli.web_routers.sessions import manage_router
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session


@pytest.mark.asyncio
async def test_maintenance_routes_refuse_live_owner_without_changing_rows(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    app = FastAPI()
    app.include_router(manage_router)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, 'ended-empty', 'cli', end_reason='complete')
        before = session_row(store, 'ended-empty')
        owner = ProfileOwnership()
        owner.reserve([tmp_path])
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
                # A held lock without a control socket reads as a starting owner: routes that hand
                # over to the gateway answer a retryable 503; offline-only owner-backfill keeps 409.
                for method, path, body, expected_status in [
                        ('POST', 'bulk-delete', {'ids': ['ended-empty']}, 503),
                        ('DELETE', 'empty', None, 503),
                        ('POST', 'owner-backfill', {}, 409),
                        ('POST', 'prune', {'older_than_days': 1}, 503)]:
                    response = await client.request(method, '/api/sessions/' + path, json=body)
                    assert response.status_code == expected_status, (path, response.text)
                    detail = response.json()['detail']
                    assert 'maintenance' in detail.lower()
                    if expected_status == 503:
                        assert detail.startswith('owner_unavailable: starting: ')
                    assert session_row(store, 'ended-empty') == before
        finally:
            owner.close()


@pytest.mark.asyncio
async def test_exclusive_offline_maintenance_preserves_bulk_behavior(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    app = FastAPI()
    app.include_router(manage_router)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, 'parent', 'cli')
        seed_session(store, 'child', 'cli', parent_session_id='parent')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
            result = await client.post('/api/sessions/bulk-delete', json={'ids': ['parent', 'absent']})
            assert result.status_code == 200, result.text
            assert result.json() == {'ok': True, 'deleted': 1, 'skipped_active': []}
            assert session_row(store, 'parent') is None
            assert session_row(store, 'child')['parent_session_id'] is None


@pytest.mark.asyncio
async def test_standalone_owner_backfill_forwards_to_live_gateway_without_409_warning(
    tmp_path, monkeypatch, caplog
):
    """Standalone web_server (:9119) beside a live gateway (:9120) delegates owner-backfill
    over the owner's loopback HTTP API with a minted native-http ticket instead of 409-spamming."""
    import logging
    from hermes_cli import gateway_client, gateway_runtime
    from hermes_cli.gateway_runtime import GatewayDiscovery, GatewayEndpoint

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    app = FastAPI()
    app.include_router(manage_router)

    seen: dict = {}

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            seen['client_kwargs'] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, *, json=None, headers=None):
            seen['url'] = url
            seen['json'] = json
            seen['headers'] = headers
            return httpx.Response(
                200,
                json={'ok': True, 'stamped': 2, 'profile': 'default'},
                request=httpx.Request('POST', url),
            )

    endpoint = GatewayEndpoint(
        profile_id=str(tmp_path.resolve()),
        instance_id='inst-live-1',
        authority_epoch=1,
        runtime_protocol=1,
        api_origin='http://127.0.0.1:9120',
        supervisor='none',
        capabilities=(),
        control_home=str(tmp_path.resolve()),
    )

    monkeypatch.setattr(
        gateway_runtime,
        'discover_gateway_endpoint',
        lambda home, timeout=1.5: GatewayDiscovery('ready', endpoint=endpoint),
    )

    def _fake_ticket(home, ep, *, purpose='interactive', **kwargs):
        seen['ticket_purpose'] = purpose
        seen['ticket_home'] = home
        return 'tok-native-http-123'

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(gateway_client, '_session_ticket', _fake_ticket)
    monkeypatch.setattr(httpx, 'AsyncClient', _FakeAsyncClient)

    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, 'ended-empty', 'cli', end_reason='complete')
        owner = ProfileOwnership()
        owner.reserve([tmp_path])
        try:
            with caplog.at_level(logging.WARNING, logger='hermes_cli.web_server'):
                async with real_async_client(
                    transport=httpx.ASGITransport(app=app), base_url='http://localhost'
                ) as client:
                    response = await client.post('/api/sessions/owner-backfill', json={})
            assert response.status_code == 200, response.text
            assert response.json() == {'ok': True, 'stamped': 2, 'profile': 'default'}
            assert seen['url'] == 'http://127.0.0.1:9120/api/sessions/owner-backfill'
            assert seen['json'] == {}
            assert seen['headers'] == {'X-Hermes-Gateway-Ticket': 'tok-native-http-123'}
            assert seen['ticket_purpose'] == 'native-http'
            assert seen['client_kwargs'].get('trust_env') is False
            assert not any('session write refused' in r.message for r in caplog.records)
        finally:
            owner.close()


@pytest.mark.asyncio
async def test_standalone_owner_backfill_returns_503_when_live_gateway_forward_fails(
    tmp_path, monkeypatch
):
    """Transport failure reaching a discovered ready owner surfaces retryable 503, never a second writer."""
    from hermes_cli import gateway_client, gateway_runtime
    from hermes_cli.gateway_runtime import GatewayDiscovery, GatewayEndpoint

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    app = FastAPI()
    app.include_router(manage_router)

    endpoint = GatewayEndpoint(
        profile_id=str(tmp_path.resolve()),
        instance_id='inst-live-2',
        authority_epoch=1,
        runtime_protocol=1,
        api_origin='http://127.0.0.1:9120',
        supervisor='none',
        capabilities=(),
        control_home=str(tmp_path.resolve()),
    )
    monkeypatch.setattr(
        gateway_runtime,
        'discover_gateway_endpoint',
        lambda home, timeout=1.5: GatewayDiscovery('ready', endpoint=endpoint),
    )
    monkeypatch.setattr(
        gateway_client,
        '_session_ticket',
        lambda home, ep, **kwargs: (_ for _ in ()).throw(gateway_client.GatewayClientError('control closed')),
    )

    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, 'ended-empty', 'cli', end_reason='complete')
        owner = ProfileOwnership()
        owner.reserve([tmp_path])
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://localhost'
            ) as client:
                response = await client.post('/api/sessions/owner-backfill', json={})
            assert response.status_code == 503, response.text
            assert response.json()['detail'] == 'owner_unreachable'
        finally:
            owner.close()
