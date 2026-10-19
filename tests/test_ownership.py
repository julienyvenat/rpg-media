import asyncio
from uuid import uuid4

import pytest
from sqlmodel import Session

from rpg_media.core.jobs import JobError
from rpg_media.core.models import Asset, BudgetReservation, Job
from .test_rest import image_request, rest
from .test_storage import headers, settings


@pytest.fixture
def portrait(rest):
    client, key, _ = rest
    submitted = client.post('/api/v1/images', json=image_request(campaign_ref=None),
        headers=headers(key, scope='media:generate', campaigns={}))
    assert submitted.status_code == 202
    asyncio.run(client.app.state.queue.run_one())
    job = client.get(submitted.headers['location'], headers=headers(key, campaigns={})).json()
    assert job['status'] == 'done'
    ident = job['asset_ids'][0].removeprefix('asset/')
    calls = []
    async def membership(actor, campaign):
        calls.append((actor['sub'], campaign))
        return 'active' if campaign is None else ('gm' if actor['sub'].startswith('service/') else 'player')
    client.app.state.queue.membership = membership
    return client, key, ident, job['id'], calls


def service(key, **changes):
    return headers(key, sub='service/characters', token_use='service', roles=['service'], role='gm', **changes)


def check(client, key, ident, **body):
    return client.post('/api/v1/assets/'+ident+'/verify-character-portrait',
        headers=service(key), json={'owner_sub':'user/alice','campaign_ref':None, **body})


def test_private_portrait_proof_does_not_grant_general_read(portrait):
    client, key, ident, _, calls = portrait
    response = check(client, key, ident)
    assert response.status_code == 200, response.text
    assert response.json() == {'asset_ref':'media:asset/'+ident, 'valid':True}
    assert response.headers['cache-control'] == 'no-store'
    assert calls == [('service/characters', None), ('user/alice', None), ('service/characters', None)]
    for suffix in ('', '/file'):
        assert client.get('/api/v1/assets/'+ident+suffix, headers=service(key, campaigns={})).status_code == 404
    assert client.get('/api/v1/assets', headers=service(key, campaigns={})).json()['total'] == 0


@pytest.mark.parametrize('changes,status', [
    ({'aud':'rpg-characters'},401), ({'scope':'media:generate'},403),
    ({'token_use':'user','sub':'user/gm','roles':['user']},403),
    ({'sub':'service/gm-agents'},403), ({'exp':1},401),
])
def test_identity_scope_and_audience(portrait, changes, status):
    client, key, ident, _, calls = portrait
    options = dict(sub='service/characters', token_use='service', roles=['service'], role='gm')
    options.update(changes)
    response = client.post('/api/v1/assets/'+ident+'/verify-character-portrait',
        headers=headers(key, **options), json={'owner_sub':'user/alice','campaign_ref':None})
    assert response.status_code == status
    assert calls == []


@pytest.mark.parametrize('body', [
    {'owner_sub':'user/alice'}, {'owner_sub':'service/characters','campaign_ref':None},
    {'owner_sub':123,'campaign_ref':None}, {'owner_sub':'user/alice\n','campaign_ref':None},
    {'owner_sub':'user/alice','campaign_ref':''},
    {'owner_sub':'user/alice','campaign_ref':None,'url':'https://attacker.test'},
])
def test_strict_input(portrait, body):
    client, key, ident, _, _ = portrait
    response = client.post('/api/v1/assets/'+ident+'/verify-character-portrait', headers=service(key), json=body)
    assert response.status_code == 422


def test_bad_uuid_and_missing_token(portrait):
    client, key, ident, _, _ = portrait
    assert check(client,key,'invalid').status_code == 422
    assert client.post('/api/v1/assets/'+ident+'/verify-character-portrait',
        json={'owner_sub':'user/alice','campaign_ref':None}).status_code == 401


@pytest.mark.parametrize('mutation', ['owner','type','mime','queued','failed','missing_job','membership','fingerprint','job_owner','job_campaign','asset_campaign'])
def test_uniform_noncompliant_assets(portrait, mutation):
    client, key, ident, job_id, _ = portrait
    with Session(client.app.state.store.engine) as session:
        asset, job = session.get(Asset,'asset/'+ident), session.get(Job,job_id)
        if mutation == 'owner': asset.owner_sub = 'user/bob'; asset.revealed = True
        elif mutation == 'type': asset.type = 'scene'
        elif mutation == 'mime': asset.mime = 'audio/mpeg'
        elif mutation in ('queued','failed'): job.status = mutation
        elif mutation == 'membership': job.asset_ids = []
        elif mutation == 'fingerprint': job.request_fingerprint = '0'*64
        elif mutation == 'job_owner': job.owner_sub = 'user/bob'
        elif mutation == 'job_campaign': job.campaign_ref = 'campaign/alpha'
        elif mutation == 'asset_campaign': asset.campaign_ref = 'campaign/alpha'
        session.add(asset)
        if mutation == 'missing_job':
            session.delete(session.get(BudgetReservation,job_id))
            session.flush()
            session.delete(job)
        else: session.add(job)
        session.commit()
    response = check(client,key,ident)
    missing = check(client,key,str(uuid4()))
    assert response.status_code == missing.status_code == 404
    assert response.json()['error'] == missing.json()['error']
    assert 'owner_sub' not in response.text and 'user/bob' not in response.text


def test_campaign_requires_exact_scope_and_current_allocation_and_owner(portrait):
    client, key, ident, job_id, calls = portrait
    with Session(client.app.state.store.engine) as session:
        for item in (session.get(Asset,'asset/'+ident), session.get(Job,job_id)):
            item.campaign_ref = 'campaign/alpha'
            session.add(item)
        session.commit()
    assert check(client,key,ident,campaign_ref='campaign/alpha').status_code == 200
    assert calls == [('service/characters',None), ('service/characters','campaign/alpha'),
                     ('user/alice',None), ('user/alice','campaign/alpha'),
                     ('service/characters',None), ('service/characters','campaign/alpha')]
    assert check(client,key,ident).status_code == 404
    assert check(client,key,ident,campaign_ref='campaign/other').status_code == 403
    # An active member cannot claim a revealed portrait owned by another member.
    assert check(client,key,ident,owner_sub='user/bob',campaign_ref='campaign/alpha').status_code == 404
    for denied_subject, denied_campaign, status in (
        ('service/characters',None,403), ('service/characters','campaign/alpha',403),
        ('user/alice',None,404), ('user/alice','campaign/alpha',404)):
        async def revoked(actor, campaign):
            if (actor['sub'],campaign) == (denied_subject,denied_campaign): return None
            return 'active' if campaign is None else ('gm' if actor['sub'].startswith('service/') else 'player')
        client.app.state.queue.membership = revoked
        assert check(client,key,ident,campaign_ref='campaign/alpha').status_code == status


@pytest.mark.parametrize('failure', [JobError('hub_unavailable'), RuntimeError('upstream secret')])
def test_hub_failure_closed(portrait, failure):
    client,key,ident,_,_ = portrait
    async def unavailable(*args): raise failure
    client.app.state.queue.membership = unavailable
    response = check(client,key,ident)
    assert response.status_code == 503 and 'upstream secret' not in response.text


@pytest.mark.parametrize('campaign', [None, 'campaign/alpha'])
def test_service_revoked_during_owner_check(portrait, campaign):
    client, key, ident, job_id, _ = portrait
    if campaign:
        with Session(client.app.state.store.engine) as session:
            for item in (session.get(Asset,'asset/'+ident), session.get(Job,job_id)):
                item.campaign_ref = campaign
                session.add(item)
            session.commit()
    owner_checked = False
    async def changed(actor, requested_campaign):
        nonlocal owner_checked
        if actor['sub'] == 'user/alice':
            owner_checked = True
            return 'active' if requested_campaign is None else 'player'
        if owner_checked and requested_campaign == campaign:
            return None
        return 'active' if requested_campaign is None else 'gm'
    client.app.state.queue.membership = changed
    assert check(client,key,ident,campaign_ref=campaign).status_code == 403
