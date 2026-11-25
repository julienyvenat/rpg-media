import pytest
from sqlmodel import Session
from tests.test_ownership import portrait, service
from tests.test_rest import rest
from tests.test_storage import settings, headers
from rpg_media.core.models import Asset,Job

URL='/api/v1/character-portraits/choices'

def get(world, body=None, params=None, auth=None):
    client,key,*_=world
    return client.post(URL,json={'owner_sub':'user/alice','campaign_ref':None} if body is None else body,params=params,headers=service(key) if auth is None else auth)


def test_narrow_projection_and_private_context(portrait):
    client,key,ident,_,calls=portrait
    result=get(portrait)
    assert result.status_code==200 and result.headers['cache-control']=='no-store'
    data=result.json()
    assert data['total']==1 and data['items'][0]['asset_ref']=='media:asset/'+ident
    assert set(data['items'][0])=={'asset_ref','label'}
    assert not any(s in result.text for s in ('PRIVATE_STORY','request_fingerprint','user/alice','provider','provenance'))
    assert calls==[('service/characters',None),('user/alice',None),('service/characters',None)]


@pytest.mark.parametrize('mutation',['owner','asset_campaign','type','mime','queued','failed','job_owner','job_campaign','fingerprint','joblink'])
def test_noncompliant_assets_are_not_counted(portrait,mutation):
    client,_,ident,jobid,_=portrait
    with Session(client.app.state.store.engine) as db:
        asset,job=db.get(Asset,'asset/'+ident),db.get(Job,jobid)
        if mutation=='owner': asset.owner_sub='user/bob'; asset.revealed=True
        if mutation=='asset_campaign': asset.campaign_ref='campaign/alpha'
        if mutation=='type': asset.type='scene'
        if mutation=='mime': asset.mime='image/svg+xml'
        if mutation in ('queued','failed'): job.status=mutation
        if mutation=='job_owner': job.owner_sub='user/bob'
        if mutation=='job_campaign': job.campaign_ref='campaign/alpha'
        if mutation=='fingerprint': job.request_fingerprint='other'
        if mutation=='joblink': job.asset_ids=[]
        db.add(asset);db.add(job);db.commit()
    result=get(portrait)
    assert result.status_code==200 and result.json()['items']==[] and result.json()['total']==0


@pytest.mark.parametrize('changes,status', [({'aud':'rpg-characters'},401),({'scope':'media:generate'},403),({'sub':'user/alice','token_use':'user','roles':['user']},403),({'sub':'service/gm-agents'},403)])
def test_identity_restrictions(portrait,changes,status):
    _,key,_,_,calls=portrait
    options={'sub':'service/characters','token_use':'service','roles':['service'],'role':'gm',**changes}
    result=get(portrait,auth=headers(key,**options))
    assert result.status_code==status and calls==[]


@pytest.mark.parametrize('denied_subject,denied_context,status', [('service/characters',None,403),('service/characters','campaign/alpha',403),('user/alice',None,404),('user/alice','campaign/alpha',404)])
def test_live_revocation_and_foreign_contexts(portrait,denied_subject,denied_context,status):
    client,_,_,_,_=portrait
    async def membership(actor,campaign):
        if (actor['sub'],campaign)==(denied_subject,denied_context): return None
        return 'active' if campaign is None else ('gm' if actor['sub'].startswith('service/') else 'player')
    client.app.state.queue.membership=membership
    assert get(portrait,{'owner_sub':'user/alice','campaign_ref':'campaign/alpha'}).status_code==status


@pytest.mark.parametrize('campaign',[None,'campaign/alpha'])
def test_service_revoked_during_owner_lookup(portrait,campaign):
    client,_,_,_,_=portrait
    seen=False
    async def membership(actor,context):
        nonlocal seen
        if actor['sub']=='user/alice':
            seen=True
            return 'active' if context is None else 'player'
        if seen and context==campaign: return None
        return 'active' if context is None else 'gm'
    client.app.state.queue.membership=membership
    assert get(portrait,{'owner_sub':'user/alice','campaign_ref':campaign}).status_code==403


def test_pagination_filters_before_total(portrait):
    client,_,ident,jobid,_=portrait
    with Session(client.app.state.store.engine) as db:
        original=db.get(Asset,'asset/'+ident); job=db.get(Job,jobid)
        for number,owner in [(1,'user/bob'),(2,'user/alice'),(3,'user/alice')]:
            clone=Asset(**original.model_dump(exclude={'id'}));clone.id='asset/00000000-0000-0000-0000-'+str(number).zfill(12);clone.owner_sub=owner
            db.add(clone)
            job.asset_ids=job.asset_ids+[clone.id]
        db.add(job);db.commit()
    first=get(portrait,params={'limit':1,'offset':0}).json()
    second=get(portrait,params={'limit':1,'offset':1}).json()
    last=get(portrait,params={'limit':1,'offset':2}).json()
    assert first['total']==second['total']==last['total']==3
    assert len({x['items'][0]['asset_ref'] for x in (first,second,last)})==3
    assert first['items'][0]['asset_ref'].endswith('000000000002')
