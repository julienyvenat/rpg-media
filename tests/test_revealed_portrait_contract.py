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


def batch(client, key, refs, *, campaigns=None, **body):
    entries = [{'asset_ref':ref, 'campaign_ref':'campaign/alpha'} for ref in refs]
    return client.post('/api/v1/character-revealed-portraits/status',
        headers=service(key, campaigns=campaigns or {'campaign/alpha':'gm'}),
        json={'viewer_sub':'user/bob', 'entries':entries, **body})


def test_batch_filters_assets_and_refreshes_membership_once(revealed, png):
    client, key, ident, _, calls = revealed
    store = client.app.state.store
    hidden = store.create(png, **metadata(owner_sub='user/other'))
    wrong_campaign = store.create(png, **metadata(campaign_ref='campaign/other'))
    wrong_type = store.create(png, **metadata(type='scene'))
    missing = 'media:asset/' + str(uuid4())
    valid = 'media:asset/' + ident
    refs = [missing, valid, 'media:' + hidden.id, 'media:' + wrong_campaign.id,
            'media:' + wrong_type.id, valid]
    response = batch(client, key, refs)
    assert response.status_code == 200 and response.json() == {'revealed_asset_refs':[valid]}
    assert response.headers['cache-control'] == 'no-store'
    assert calls == [('service/characters',None), ('service/characters','campaign/alpha'),
        ('user/bob',None), ('user/bob','campaign/alpha'),
        ('service/characters',None), ('service/characters','campaign/alpha')]


def test_batch_multiple_campaigns_in_one_request(revealed, png):
    client, key, ident, _, calls = revealed
    other = client.app.state.store.create(png, **metadata(campaign_ref='campaign/beta'))
    with Session(client.app.state.store.engine) as session:
        row = session.get(Asset, other.id)
        row.revealed = True
        session.add(row)
        session.commit()
    first, second = 'media:asset/' + ident, 'media:' + other.id
    entries = [{'asset_ref':first, 'campaign_ref':'campaign/alpha'},
               {'asset_ref':second, 'campaign_ref':'campaign/beta'},
               {'asset_ref':first, 'campaign_ref':'campaign/beta'}]
    response = batch(client, key, [], campaigns={'campaign/alpha':'gm', 'campaign/beta':'gm'}, entries=entries)
    assert response.status_code == 200 and response.json() == {'revealed_asset_refs':[first, second]}
    assert calls.count(('service/characters','campaign/alpha')) == 2
    assert calls.count(('service/characters','campaign/beta')) == 2
    assert calls.count(('user/bob','campaign/alpha')) == 1
    assert calls.count(('user/bob','campaign/beta')) == 1


def test_batch_accepts_200_and_rejects_201_or_malformed_refs(revealed):
    client, key, ident, _, _ = revealed
    good = 'media:asset/' + ident
    assert batch(client, key, [good] * 200).json() == {'revealed_asset_refs':[good]}
    for refs in ([], [good] * 201, [good, 'media:asset/bad'], [good, 123],
                 [good, 'MEDIA:ASSET/' + ident]):
        assert batch(client, key, refs).status_code == 422
    assert batch(client, key, [good], entries=[{'asset_ref':good,'campaign_ref':None}]).status_code == 422


def test_batch_revocation_and_service_claims(revealed):
    client, key, ident, _, _ = revealed
    good = 'media:asset/' + ident
    async def revoked(actor, campaign):
        if actor['sub'] == 'user/bob' and campaign == 'campaign/alpha': return None
        return 'active' if campaign is None else 'gm'
    client.app.state.queue.membership = revoked
    assert batch(client, key, [good]).status_code == 403
    response = client.post('/api/v1/character-revealed-portraits/status',
        headers=headers(key, sub='service/gm-agents', token_use='service', roles=['service'], role='gm'),
        json={'viewer_sub':'user/bob','entries':[{'asset_ref':good,'campaign_ref':'campaign/alpha'}]})
    assert response.status_code == 403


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
