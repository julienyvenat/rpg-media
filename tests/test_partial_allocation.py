"""A hub 403 for one campaign means 'media is not allocated there', not an outage (defect 6)."""
import json
from dataclasses import replace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from rpg_media.api.app import create_app
from rpg_media.core.membership import HubMembership
from .test_storage import headers, settings, png, metadata  # noqa: F401

ALLOCATED, OTHER1, OTHER2 = 'campaign/alpha', 'campaign/beta', 'campaign/gamma'
ROLES = {ALLOCATED: 'gm', OTHER1: 'gm', OTHER2: 'player'}


class Hub:
    """Hub double: ``allocated`` answers like identity/check; every other campaign gets ``other`` (default 403)."""
    def __init__(self):
        self.other = lambda request: httpx.Response(403, json={'error': {'code': 'forbidden'}})
        self.calls = []

    def __call__(self, request):
        campaign = request.url.params.get('campaign_ref', '')
        self.calls.append(campaign)
        if campaign == ALLOCATED:
            return httpx.Response(200, json={'subject': request.url.params['subject'], 'campaign_ref': campaign,
                                             'active': True, 'role': ROLES[campaign]})
        return self.other(request)


@pytest.fixture
def env(settings, tmp_path, png):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid='test-key', use='sig', alg='RS256')
    jwks = tmp_path / 'public.json'
    jwks.write_text(json.dumps({'keys': [jwk]}))
    token = tmp_path / 'hub.token'
    token.write_text('PRIVATE_TOKEN')
    token.chmod(0o600)
    hub = Hub()
    membership = HubMembership(token_file=token, transport=httpx.MockTransport(hub))
    app = create_app(replace(settings, development=True, issuer='urn:rpg:dev:local', jwks_file=jwks),
                     membership=membership, run_worker=False)
    with TestClient(app) as client:
        store = client.app.state.store
        assets = {c: store.create(png, **metadata(campaign_ref=c, owner_sub='user/gm')).id.removeprefix('asset/')
                  for c in ROLES}
        yield client, key, hub, assets


def user(key):
    now_headers = headers(key, sub='user/alice', campaign=ALLOCATED, role='gm', campaigns=ROLES)
    return now_headers


def status(client, key, ident, suffix=''):
    return client.get('/api/v1/assets/' + ident + suffix, headers=user(key)).status_code


def test_unallocated_campaigns_do_not_break_the_allocated_one(env, png):
    client, key, hub, assets = env
    assert status(client, key, assets[ALLOCATED]) == 200
    file = client.get('/api/v1/assets/' + assets[ALLOCATED] + '/file', headers=user(key))
    assert file.status_code == 200 and file.content == png
    page = client.get('/api/v1/assets', headers=user(key))
    assert page.status_code == 200 and page.json()['total'] == 1
    assert {OTHER1, OTHER2} <= set(hub.calls)


@pytest.mark.parametrize('campaign', [OTHER1, OTHER2])
def test_asset_of_unallocated_campaign_is_refused_like_an_absent_one(env, campaign):
    client, key, _, assets = env
    refused = client.get('/api/v1/assets/' + assets[campaign], headers=user(key))
    absent = client.get('/api/v1/assets/00000000-0000-4000-8000-000000000000', headers=user(key))
    assert refused.status_code == absent.status_code == 404 and refused.json()['error'] == absent.json()['error']
    assert status(client, key, assets[campaign], '/file') == 404


def test_all_campaigns_refused_grants_nothing(env):
    client, key, hub, assets = env
    hub.other = lambda request: httpx.Response(403)
    only_other = headers(key, sub='user/alice', campaign=OTHER1, role='gm')
    for ident in assets.values():
        assert client.get('/api/v1/assets/' + ident, headers=only_other).status_code == 404
    assert client.get('/api/v1/assets', headers=only_other).json()['total'] == 0


@pytest.mark.parametrize('answer', [
    lambda r: httpx.Response(500), lambda r: httpx.Response(503), lambda r: httpx.Response(429),
    lambda r: httpx.Response(401), lambda r: httpx.Response(302, headers={'location': '/x'}),
    lambda r: httpx.Response(200, json={'active': 'true'}),
    lambda r: httpx.Response(200, content=b'not json'),
    lambda r: httpx.Response(404, json={}),
    lambda r: (_ for _ in ()).throw(httpx.ConnectError('down'))])
def test_real_failures_on_another_campaign_are_503_and_grant_nothing(env, answer):
    client, key, hub, assets = env
    hub.other = answer
    for campaign, ident in assets.items():
        # Lire un asset ne vérifie que sa campagne (YVE-512) : la panne d'une autre ne le touche pas. Un asset que le
        # jeton n'ouvre pas (joueur, non révélé) reste 404 sans demander au hub ; sinon la panne refuse la lecture.
        expected = {ALLOCATED: 200, OTHER1: 503, OTHER2: 404}[campaign]
        assert status(client, key, ident) == expected
        assert status(client, key, ident, '/file') == expected
    assert client.get('/api/v1/assets', headers=user(key)).status_code == 503


def test_total_hub_outage_is_503_even_for_the_allocated_campaign(env):
    client, key, hub, assets = env
    hub.other = lambda r: httpx.Response(500)
    hub.__class__.__call__, original = (lambda self, request: httpx.Response(500)), hub.__class__.__call__
    try:
        assert status(client, key, assets[ALLOCATED]) == 503
    finally:
        hub.__class__.__call__ = original


def test_403_is_not_cached_allocation_appearing_is_seen_at_once(env):
    client, key, hub, assets = env
    assert status(client, key, assets[OTHER1]) == 404
    hub.other = lambda r: httpx.Response(200, json={
        'subject': 'user/alice', 'campaign_ref': r.url.params['campaign_ref'], 'active': True,
        'role': ROLES[r.url.params['campaign_ref']]})
    assert status(client, key, assets[OTHER1]) == 200


def test_unscoped_check_403_is_still_unavailable(tmp_path):
    import asyncio
    from rpg_media.core.jobs import JobError
    from rpg_media.core.membership import CampaignNotAllocated
    token = tmp_path / 't'
    token.write_text('PRIVATE_TOKEN')
    token.chmod(0o600)
    check = HubMembership(token_file=token, transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    with pytest.raises(JobError, match='hub_unavailable') as info:
        asyncio.run(check({'sub': 'user/alice'}, None))
    assert not isinstance(info.value, CampaignNotAllocated)
    with pytest.raises(CampaignNotAllocated):
        asyncio.run(check({'sub': 'user/alice'}, ALLOCATED))


@pytest.mark.parametrize('answer', [
    {'active': True, 'role': 'player'},
    {'active': False, 'role': None}])
def test_hub_role_overrides_jwt_claimed_gm(env, answer):
    """The JWT claims gm on ALLOCATED but the hub says player/inactive: access is refused."""
    client, key, hub, assets = env
    hub.__class__.__call__, original = (lambda self, request: httpx.Response(200, json={
        'subject': request.url.params['subject'], 'campaign_ref': request.url.params['campaign_ref'], **answer})), \
        hub.__class__.__call__
    try:
        assert status(client, key, assets[ALLOCATED]) == 404
        assert status(client, key, assets[ALLOCATED], '/file') == 404
        assert client.get('/api/v1/assets', headers=user(key)).json()['total'] == 0
    finally:
        hub.__class__.__call__ = original


def test_campaign_not_allocated_is_logged_once_per_campaign_without_secrets(env, caplog):
    import logging
    client, key, hub, assets = env
    with caplog.at_level(logging.WARNING, logger='rpg.media'):
        assert client.get('/api/v1/assets', headers=user(key)).status_code == 200
    records = [r for r in caplog.records if getattr(r, 'event', None) == 'campaign_not_allocated']
    assert sorted(r.campaign for r in records) == [OTHER1, OTHER2]
    from rpg_media.core.observability import JsonFormatter
    out = ' '.join(JsonFormatter().format(r) for r in records)
    assert 'campaign_not_allocated' in out and 'PRIVATE_TOKEN' not in out and 'user/alice' not in out
