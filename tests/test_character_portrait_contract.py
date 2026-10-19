import asyncio
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import httpx
import jwt
from fastapi.testclient import TestClient
from sqlmodel import Session

from rpg_media.providers.images import FakeImageProvider, ImageResult, OpenRouterImageProvider, ProviderError
from rpg_media.providers.registry import ProviderRegistry, image_provider_key
from rpg_media.api.app import create_app
from rpg_media.core.membership import HubMembership
from rpg_media.core.models import Job
from .test_rest import rest
from .test_storage import headers, settings
from .test_visibility_real_hub import real_hub


def service(key, scope):
    return headers(key, sub='service/characters', token_use='service', roles=['service'],
                   role='gm', scope=scope)


def body(campaign='campaign/alpha', owner='user/alice'):
    return {'owner_sub': owner, 'campaign_ref': campaign,
            'image': {'type': 'portrait', 'prompt': 'Private heroic portrait', 'width': 64, 'height': 64}}


def free_provider(client, monkeypatch):
    provider = OpenRouterImageProvider(model='test/free-image', api_key='test')
    registry = ProviderRegistry({image_provider_key(provider.model): provider},
                                image_models=[provider.model], default_image_model=provider.model)
    client.app.state.queue.providers = registry

    async def validate(self):
        return ['image']

    async def generate(self, request):
        result = await FakeImageProvider().generate(request)
        return ImageResult(result.content, result.mime, self.name, self.model, Decimal('0'))

    monkeypatch.setattr(OpenRouterImageProvider, 'validate_free_model', validate)
    monkeypatch.setattr(OpenRouterImageProvider, 'generate', generate)
    return provider


def test_generate_poll_and_file_bound_to_current_owner(rest, monkeypatch):
    client, key, _ = rest
    async def membership(actor, campaign):
        return 'active' if campaign is None else ('gm' if actor['sub'].startswith('service/') else 'player')
    client.app.state.queue.membership = membership
    free_provider(client, monkeypatch)
    submitted = client.post('/api/v1/character-portraits/jobs', json=body(),
                            headers=service(key, 'media:generate'))
    assert submitted.status_code == 202, submitted.text
    assert submitted.headers['cache-control'] == 'no-store'
    assert 'location' not in submitted.headers
    job_id = submitted.json()['id'].removeprefix('job/')
    assert 'Private heroic portrait' not in submitted.text
    assert submitted.json()['cost_estimate']['amount'] == '0'
    status_path = f'/api/v1/character-portraits/jobs/{job_id}/status'
    identity = {'owner_sub': 'user/alice', 'campaign_ref': 'campaign/alpha'}
    assert client.post(status_path, json=identity, headers=service(key, 'media:read')).json()['status'] == 'queued'
    asyncio.run(client.app.state.queue.run_one())
    completed = client.post(status_path, json=identity, headers=service(key, 'media:read'))
    assert completed.status_code == 200 and completed.json()['status'] == 'done'
    asset_id = completed.json()['asset_ids'][0].removeprefix('asset/')
    file_path = f'/api/v1/assets/{asset_id}/character-portrait-file'
    image = client.post(file_path, json=identity, headers=service(key, 'media:read'))
    assert image.status_code == 200 and image.content.startswith(b'\x89PNG')
    assert image.headers['cache-control'] == 'no-store'
    assert image.headers['x-content-type-options'] == 'nosniff'
    for wrong in ({'owner_sub': 'user/bob', 'campaign_ref': 'campaign/alpha'},
                  {'owner_sub': 'user/alice', 'campaign_ref': None}):
        assert client.post(status_path, json=wrong, headers=service(key, 'media:read')).status_code == 404
        assert client.post(file_path, json=wrong, headers=service(key, 'media:read')).status_code == 404
    assert client.post(status_path, json=identity, headers=headers(key)).status_code == 403
    assert client.post(file_path, json=identity, headers=headers(key)).status_code == 403

    async def revoked(actor, campaign):
        if actor['sub'] == 'user/alice' and campaign == 'campaign/alpha':
            return None
        return 'active' if campaign is None else 'gm'
    client.app.state.queue.membership = revoked
    assert client.post(status_path, json=identity, headers=service(key, 'media:read')).status_code == 404
    assert client.post(file_path, json=identity, headers=service(key, 'media:read')).status_code == 404


def test_generation_requires_free_model_and_strict_portrait(rest, monkeypatch):
    client, key, _ = rest
    async def membership(actor, campaign):
        return 'active' if campaign is None else ('gm' if actor['sub'].startswith('service/') else 'player')
    client.app.state.queue.membership = membership
    provider = free_provider(client, monkeypatch)
    url = '/api/v1/character-portraits/jobs'
    auth = service(key, 'media:generate')
    assert client.post(url, json=body() | {'image': body()['image'] | {'type':'scene'}}, headers=auth).status_code == 422
    assert client.post(url, json=body() | {'provider':'fake-image'}, headers=auth).status_code == 422
    assert client.post(url, json=body(), headers=service(key, 'media:read')).status_code == 403
    async def not_free(self):
        raise ProviderError('cost_not_free')
    monkeypatch.setattr(OpenRouterImageProvider, 'validate_free_model', not_free)
    denied = client.post(url, json=body(), headers=auth)
    assert denied.status_code == 422
    assert denied.json()['error']['details'][0]['code'] == 'cost_not_free'
    assert client.app.state.queue.claim() is None


def test_worker_rechecks_characters_service_before_provider_send(rest, monkeypatch):
    client, key, _ = rest
    free_provider(client, monkeypatch)
    state = {'service_active': True, 'calls': 0}
    async def membership(actor, campaign):
        if actor['sub'] == 'service/characters' and not state['service_active']:
            return None
        return 'active' if campaign is None else ('gm' if actor['sub'].startswith('service/') else 'player')
    client.app.state.queue.membership = membership
    submitted = client.post('/api/v1/character-portraits/jobs', json=body(),
                            headers=service(key, 'media:generate'))
    assert submitted.status_code == 202
    job_id = submitted.json()['id']

    async def never_sent(self, request):
        state['calls'] += 1
        raise AssertionError('provider must not be invoked')
    monkeypatch.setattr(OpenRouterImageProvider, 'generate', never_sent)
    state['service_active'] = False
    asyncio.run(client.app.state.queue.run_one())
    with Session(client.app.state.store.engine) as session:
        job = session.get(Job, job_id)
        assert job.status == 'failed' and job.error_code == 'forbidden' and not job.asset_ids
    assert state['calls'] == 0


def test_service_revoked_just_before_remote_send(rest, monkeypatch):
    client, key, _ = rest
    free_provider(client, monkeypatch)
    state = {'active': True, 'sent': False}
    async def membership(actor, campaign):
        if actor['sub'] == 'service/characters' and not state['active']:
            return None
        return 'active' if campaign is None else ('gm' if actor['sub'].startswith('service/') else 'player')
    client.app.state.queue.membership = membership
    submitted = client.post('/api/v1/character-portraits/jobs', json=body(),
                            headers=service(key, 'media:generate'))
    assert submitted.status_code == 202

    async def revoked_before_send(self, request):
        state['active'] = False
        await self.before_send()
        state['sent'] = True
        raise AssertionError('remote send must not happen')
    monkeypatch.setattr(OpenRouterImageProvider, 'generate', revoked_before_send)
    asyncio.run(client.app.state.queue.run_one())
    with Session(client.app.state.store.engine) as session:
        job = session.get(Job, submitted.json()['id'])
        assert job.status == 'failed' and job.error_code == 'forbidden'
    assert state['sent'] is False


def test_real_hub_service_token_owner_and_campaign(settings, tmp_path, monkeypatch, real_hub):
    _, hub, command = real_hub
    jwks = tmp_path / 'hub-jwks.json'
    jwks.write_text(httpx.get(hub['origin'] + '/.well-known/jwks.json', trust_env=False).text)
    configured = replace(settings, development=True, issuer=hub['origin'], jwks_file=jwks)
    membership = HubMembership(hub['origin'], hub['token_file'], development=True)
    authorization = {'Authorization': 'Bearer ' + hub['tokens']['characters']}
    owner = jwt.decode(hub['tokens']['alice'], options={'verify_signature': False})['sub']
    with TestClient(create_app(configured, membership=membership, run_worker=False)) as client:
        free_provider(client, monkeypatch)
        request = body(campaign=hub['campaign'], owner=owner)
        submitted = client.post('/api/v1/character-portraits/jobs', json=request, headers=authorization)
        assert submitted.status_code == 202, submitted.text
        asyncio.run(client.app.state.queue.run_one())
        job_id = submitted.json()['id'].removeprefix('job/')
        status = client.post(f'/api/v1/character-portraits/jobs/{job_id}/status', headers=authorization,
                             json={'owner_sub': owner, 'campaign_ref': hub['campaign']})
        assert status.status_code == 200 and status.json()['status'] == 'done'
        asset_id = status.json()['asset_ids'][0].removeprefix('asset/')
        file = f'/api/v1/assets/{asset_id}/character-portrait-file'
        assert client.post(file, headers=authorization,
                           json={'owner_sub': owner, 'campaign_ref': hub['campaign']}).status_code == 200
        command('exclude')
        assert client.post(file, headers=authorization,
                           json={'owner_sub': owner, 'campaign_ref': hub['campaign']}).status_code == 404
