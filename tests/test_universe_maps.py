"""Cartes d'univers générées pour le codex (CDC « Créer un univers par chat », lot 6) : route déléguée service/codex."""
import asyncio

from sqlmodel import Session

from rpg_media.core.models import Asset, Job
from rpg_media.providers.images import ImageRequest
from rpg_media.providers.images import OpenRouterImageProvider
from .test_character_portrait_contract import free_provider
from .test_rest import rest  # noqa: F401
from .test_storage import headers, settings  # noqa: F401

UNIVERSE = 'codex:universe/aria'


def codex(key, scope):
    return headers(key, sub='service/codex', token_use='service', roles=['service'], campaigns={}, scope=scope)


def body(owner='user/alice', universe=UNIVERSE, **image):
    return {'owner_sub': owner, 'universe_ref': universe,
            'image': {'type': 'map', 'prompt': 'Archipel aux trois volcans', 'width': 96, 'height': 64, **image}}


def active(state=None):
    state = state if state is not None else {}

    async def membership(actor, campaign):
        if state.get(actor['sub']) is False:
            return None
        return 'active' if campaign is None else None
    return membership


def test_codex_generates_a_map_owned_by_the_member_outside_any_campaign(rest, monkeypatch):
    client, key, _ = rest
    client.app.state.queue.membership = active()
    free_provider(client, monkeypatch)
    submitted = client.post('/api/v1/universe-maps/jobs', json=body(), headers=codex(key, 'media:generate'))
    assert submitted.status_code == 202, submitted.text
    assert submitted.headers['cache-control'] == 'no-store' and 'Archipel' not in submitted.text
    job_id = submitted.json()['id'].removeprefix('job/')
    identity = {'owner_sub': 'user/alice', 'universe_ref': UNIVERSE}
    status = f'/api/v1/universe-maps/jobs/{job_id}/status'
    assert client.post(status, json=identity, headers=codex(key, 'media:read')).json()['status'] == 'queued'
    asyncio.run(client.app.state.queue.run_one())
    done = client.post(status, json=identity, headers=codex(key, 'media:read')).json()
    assert done['status'] == 'done'
    asset_id = done['asset_ids'][0].removeprefix('asset/')
    with Session(client.app.state.store.engine) as session:
        asset = session.get(Asset, 'asset/' + asset_id)
        job = session.get(Job, 'job/' + job_id)
        assert (asset.type, asset.owner_sub, asset.campaign_ref, asset.universe_ref) == ('map', 'user/alice', None, UNIVERSE)
        assert job.request['style']['id'] == 'style/world-map' and job.request['character_delegator']['sub'] == 'service/codex'
    file = f'/api/v1/universe-maps/jobs/{job_id}/assets/{asset_id}/file'
    image = client.post(file, json=identity, headers=codex(key, 'media:read'))
    assert image.status_code == 200 and image.content.startswith(b'\x89PNG')
    assert image.headers['x-content-type-options'] == 'nosniff' and image.headers['cache-control'] == 'no-store'
    # Another member, another universe, another service or a user token never reach the job or the image.
    for wrong in ({'owner_sub': 'user/bob', 'universe_ref': UNIVERSE}, {'owner_sub': 'user/alice', 'universe_ref': 'codex:universe/other'}):
        assert client.post(status, json=wrong, headers=codex(key, 'media:read')).status_code == 404
        assert client.post(file, json=wrong, headers=codex(key, 'media:read')).status_code == 404
    characters = headers(key, sub='service/characters', token_use='service', roles=['service'], campaigns={}, scope='media:read')
    for auth in (characters, headers(key)):
        assert client.post(status, json=identity, headers=auth).status_code == 403
        assert client.post(file, json=identity, headers=auth).status_code == 403
    # A revoked member loses the map at once.
    client.app.state.queue.membership = active({'user/alice': False})
    assert client.post(file, json=identity, headers=codex(key, 'media:read')).status_code == 404


def test_map_generation_is_strict(rest, monkeypatch):
    client, key, _ = rest
    client.app.state.queue.membership = active()
    free_provider(client, monkeypatch)
    url, auth = '/api/v1/universe-maps/jobs', codex(key, 'media:generate')
    assert client.post(url, json=body(type='scene'), headers=auth).status_code == 422
    assert client.post(url, json=body(universe='campaign/alpha'), headers=auth).status_code == 422
    assert client.post(url, json=body() | {'campaign_ref': 'campaign/alpha'}, headers=auth).status_code == 422
    assert client.post(url, json=body() | {'provider': 'fake-image'}, headers=auth).status_code == 422
    assert client.post(url, json=body(), headers=codex(key, 'media:read')).status_code == 403
    # An inactive service generates nothing.
    client.app.state.queue.membership = active({'service/codex': False})
    assert client.post(url, json=body(), headers=auth).status_code == 403
    assert client.app.state.queue.claim() is None


def test_worker_rechecks_codex_before_provider_send(rest, monkeypatch):
    client, key, _ = rest
    state = {}
    client.app.state.queue.membership = active(state)
    free_provider(client, monkeypatch)
    submitted = client.post('/api/v1/universe-maps/jobs', json=body(), headers=codex(key, 'media:generate'))
    assert submitted.status_code == 202

    async def never_sent(self, request):
        raise AssertionError('provider must not be invoked')
    monkeypatch.setattr(OpenRouterImageProvider, 'generate', never_sent)
    state['service/codex'] = False
    asyncio.run(client.app.state.queue.run_one())
    with Session(client.app.state.store.engine) as session:
        job = session.get(Job, submitted.json()['id'])
        assert job.status == 'failed' and job.error_code == 'forbidden'


def test_map_is_a_plain_image_type_too():
    request = ImageRequest(type='map', prompt='Côte', width=1536, height=1024)
    assert request.type == 'map'
