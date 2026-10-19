from uuid import uuid4

import pytest
from sqlmodel import Session

from rpg_media.core.models import Asset
from .test_rest import rest
from .test_storage import headers, metadata, png, settings


@pytest.fixture
def revealed(rest, png):
    client, key, _ = rest
    asset = client.app.state.store.create(png, **metadata())
    with Session(client.app.state.store.engine) as session:
        row = session.get(Asset, asset.id)
        row.revealed = True
        session.add(row)
        session.commit()
    calls = []
    async def membership(actor, campaign):
        calls.append((actor['sub'], campaign))
        return 'active' if campaign is None else ('gm' if actor['sub'] == 'service/characters' else 'player')
    client.app.state.queue.membership = membership
    return client, key, asset.id.removeprefix('asset/'), png, calls


def service(key, **changes):
    return headers(key, sub='service/characters', token_use='service', roles=['service'], role='gm', **changes)


def call(client, key, ident, suffix='status', **body):
    return client.post(f'/api/v1/assets/{ident}/character-revealed-portrait-{suffix}',
        headers=service(key), json={'viewer_sub':'user/bob', 'campaign_ref':'campaign/alpha', **body})


def test_revealed_portrait_status_and_file_for_non_owner_member(revealed):
    client, key, ident, png, calls = revealed
    proof = call(client, key, ident)
    assert proof.status_code == 200 and proof.json() == {
        'asset_ref':f'media:asset/{ident}', 'revealed':True}
    assert proof.headers['cache-control'] == 'no-store'
    image = call(client, key, ident, 'file')
    assert image.status_code == 200 and image.content == png
    assert image.headers['content-type'] == 'image/png'
    assert image.headers['cache-control'] == 'no-store'
    assert image.headers['x-content-type-options'] == 'nosniff'
    assert calls[:6] == [('service/characters',None), ('service/characters','campaign/alpha'),
        ('user/bob',None), ('user/bob','campaign/alpha'),
        ('service/characters',None), ('service/characters','campaign/alpha')]


@pytest.mark.parametrize('mutation', ['hidden', 'wrong_type', 'wrong_campaign', 'wrong_mime', 'missing'])
def test_only_revealed_portrait_in_exact_campaign(revealed, mutation):
    client, key, ident, _, _ = revealed
    if mutation != 'missing':
        with Session(client.app.state.store.engine) as session:
            asset = session.get(Asset, 'asset/'+ident)
            if mutation == 'hidden': asset.revealed = False
            elif mutation == 'wrong_type': asset.type = 'scene'
            elif mutation == 'wrong_campaign': asset.campaign_ref = 'campaign/other'
            elif mutation == 'wrong_mime': asset.mime = 'audio/mpeg'
            session.add(asset)
            session.commit()
    else:
        ident = str(uuid4())
    for suffix in ('status','file'):
        assert call(client, key, ident, suffix).status_code == 404


@pytest.mark.parametrize('subject,campaign', [
    ('service/characters',None), ('service/characters','campaign/alpha'),
    ('user/bob',None), ('user/bob','campaign/alpha')])
def test_fresh_hub_revocation_denies_revealed_file(revealed, subject, campaign):
    client, key, ident, _, _ = revealed
    async def membership(actor, requested):
        if (actor['sub'], requested) == (subject,campaign): return None
        return 'active' if requested is None else ('gm' if actor['sub'].startswith('service/') else 'player')
    client.app.state.queue.membership = membership
    assert call(client, key, ident).status_code == 403
    assert call(client, key, ident, 'file').status_code == 403


@pytest.mark.parametrize('changes,status', [
    ({'aud':'rpg-characters'},401), ({'scope':'media:generate'},403),
    ({'token_use':'user', 'sub':'user/gm', 'roles':['user']},403),
    ({'sub':'service/gm-agents'},403), ({'role':'player'},403)])
def test_service_identity_claims_required(revealed, changes, status):
    client, key, ident, _, _ = revealed
    options = dict(sub='service/characters', token_use='service', roles=['service'], role='gm')
    options.update(changes)
    for suffix in ('status','file'):
        response = client.post(f'/api/v1/assets/{ident}/character-revealed-portrait-{suffix}',
            headers=headers(key, **options), json={'viewer_sub':'user/bob', 'campaign_ref':'campaign/alpha'})
        assert response.status_code == status


@pytest.mark.parametrize('body', [
    {'viewer_sub':'user/bob'}, {'viewer_sub':'user/bob','campaign_ref':None},
    {'viewer_sub':'service/characters','campaign_ref':'campaign/alpha'},
    {'viewer_sub':'user/bob','campaign_ref':'campaign/alpha', 'owner_sub':'user/alice'}])
def test_strict_viewer_input(revealed, body):
    client, key, ident, _, _ = revealed
    assert client.post(f'/api/v1/assets/{ident}/character-revealed-portrait-status',
        headers=service(key), json=body).status_code == 422
