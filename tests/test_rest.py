import asyncio
from dataclasses import replace
import json
import os
import time

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
import httpx
import jwt
import pytest

from rpg_media.api.app import create_app
from rpg_media.core.membership import HubMembership
from rpg_media.core.jobs import JobError
from .test_storage import headers, metadata, png, settings


@pytest.fixture
def rest(settings,tmp_path):
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    jwk=json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid='test-key',use='sig',alg='RS256')
    path=tmp_path/'public.json'
    path.write_text(json.dumps({'keys':[jwk]}))
    calls=[]
    async def membership(principal,campaign):
        calls.append((principal['sub'],campaign))
        return principal['campaigns'].get(campaign) if campaign else 'active'
    app=create_app(replace(settings,development=True,issuer='urn:rpg:dev:local',jwks_file=path),
                   membership=membership,run_worker=False)
    with TestClient(app) as client:
        yield client,key,calls


def image_request(**changes):
    return {'image':{'type':'portrait','prompt':'PRIVATE_STORY','width':64,'height':64},
            'campaign_ref':'campaign/alpha','provider':'fake-image',**changes}


def test_post_poll_safe_metadata_and_cache_membership(rest):
    client,key,calls=rest
    auth=headers(key,scope='media:generate')
    first=client.post('/api/v1/images',json=image_request(),headers=auth)
    assert first.status_code==202 and first.json()['status']=='queued'
    assert first.headers['cache-control']=='no-store'
    location=first.headers['location']
    assert 'PRIVATE_STORY' not in first.text and 'request' not in first.json()
    asyncio.run(client.app.state.queue.run_one())
    done=client.get(location,headers=headers(key))
    assert done.status_code==200 and done.json()['status']=='done'
    asset_id=done.json()['asset_ids'][0].removeprefix('asset/')
    view=client.get('/api/v1/assets/'+asset_id,headers=headers(key,sub='user/gm',role='gm')).json()
    assert view['url'].endswith('/file') and 'generation_parameters' not in view
    assert 'PRIVATE_STORY' not in json.dumps(view)
    assert client.post('/api/v1/images',json=image_request(),headers=auth).json()['id']==first.json()['id']
    assert len(calls)==5  # submit, worker, per-segment, metadata membership, cache submit
    async def excluded(*args):
        return None
    client.app.state.queue.membership=excluded
    denied=client.post('/api/v1/images',json=image_request(),headers=auth)
    assert denied.status_code==403
    assert client.get(location,headers=headers(key,sub='user/bob')).status_code==404


def test_speech_and_dedicated_route_schema(rest):
    client,key,_=rest
    auth=headers(key,scope='media:generate')
    body={'speech':{'text':'Bonjour. '*1000,'lang':'fr','format':'wav'},'campaign_ref':'campaign/alpha','provider':'fake-speech'}
    response=client.post('/api/v1/speech',json=body,headers=auth)
    assert response.status_code==202
    asyncio.run(client.app.state.queue.run_one())
    job=client.get(response.headers['location'],headers=headers(key)).json()
    assert job['status']=='done' and len(job['asset_ids'])>1
    assert ''.join(segment['text'] for segment in job['segments'])==body['speech']['text']
    assert [segment['asset_id'] for segment in job['segments']]==job['asset_ids']
    assert job['cost_estimate']=={'amount':'0','currency':'EUR'}
    assert client.post('/api/v1/images',json=body,headers=auth).status_code==422
    assert client.post('/api/v1/speech',json=image_request(),headers=auth).status_code==422


def test_list_filters_visibility_before_count_and_pagination(rest,png):
    client,key,_=rest
    store=client.app.state.store
    for changes in ({'owner_sub':'user/bob'}, {'campaign_ref':'campaign/other'},
                    {'owner_sub':'user/bob','revealed':True}, {}, {'universe_ref':'codex:universe/other'}):
        store.create(png,**metadata(**{'universe_ref':'codex:universe/alpha','generation_parameters':{'request':{'prompt':'SECRET'}},**changes}))
    url='/api/v1/assets?universe_ref=codex:universe/alpha&type=portrait&limit=1'
    result=client.get(url,headers=headers(key)).json()
    assert result['total']==1 and len(result['items'])==1 and result['limit']==1 and result['offset']==0
    second=client.get(url+'&offset=1',headers=headers(key)).json()
    assert second['total']==1 and second['items']==[]
    assert 'SECRET' not in json.dumps(result) and 'private secret prompt' not in json.dumps(second)
    assert client.get(url,headers=headers(key,sub='user/gm',role='gm')).json()['total']==3
    machine=headers(key,sub='service/media',token_use='service',roles=['service'],role='gm')
    assert client.get(url,headers=machine).json()['total']==3
    wrong=headers(key,sub='service/media',token_use='service',roles=['service'],role='player')
    assert client.get(url,headers=wrong).json()['total']==0


def test_list_revealed_only_for_the_players_journal(rest,png):
    """CDC Exports PDF, lot 2 : la version joueurs du journal, même demandée par le MJ, n'embarque que les images
    révélées ; le filtre s'applique après la visibilité, avant le total."""
    client,key,_=rest
    store=client.app.state.store
    for changes in ({'revealed':True}, {}, {'campaign_ref':'campaign/other','revealed':True}):
        store.create(png,**metadata(**{'campaign_ref':'campaign/alpha','type':'scene',**changes}))
    gm=headers(key,sub='user/gm',role='gm')
    url='/api/v1/assets?campaign_ref=campaign/alpha&type=scene'
    assert client.get(url,headers=gm).json()['total']==2
    revealed=client.get(url+'&revealed=true',headers=gm).json()
    assert revealed['total']==1 and [item['revealed'] for item in revealed['items']]==[True]
    assert client.get(url+'&revealed=false',headers=gm).json()['total']==1
    assert client.get(url+'&revealed=true',headers=headers(key)).json()['total']==1
    assert client.get(url+'&revealed=maybe',headers=gm).status_code==422


def test_scopes_service_auth_and_validation_are_safe(rest):
    client,key,_=rest
    assert client.post('/api/v1/images',json=image_request()).status_code==401
    assert client.post('/api/v1/images',json=image_request(),headers=headers(key)).status_code==403
    machine=headers(key,sub='service/gm-agents',token_use='service',roles=['service'],role='gm',scope='media:generate')
    assert client.post('/api/v1/images',json=image_request(),headers=machine).status_code==202
    machine=headers(key,sub='service/gm-agents',token_use='service',roles=['service'],role='player',scope='media:generate')
    assert client.post('/api/v1/images',json=image_request(),headers=machine).status_code==403
    for query in ('limit=0','limit=201','offset=-1','lang=es','type=secret'):
        response=client.get('/api/v1/assets?'+query,headers=headers(key))
        assert response.status_code==422 and response.json()['error']['code']=='validation_error'
    response=client.post('/api/v1/images',json=image_request(provider='unknown'),headers=headers(key,scope='media:generate'))
    assert response.status_code==503 and response.json()['error']['code']=='service_unavailable'
    assert response.headers['x-request-id']==response.json()['request_id']
    schema=client.get('/api/openapi.json').json()
    for path in ('/api/v1/images','/api/v1/speech','/api/v1/jobs/{ident}','/api/v1/assets'):
        assert path in schema['paths']
    models=schema['components']['schemas']
    assert set(models['LocalizedText']['properties'])=={'en','fr'}
    assert models['AssetView']['properties']['title']['$ref'].endswith('/LocalizedText')
    assert models['StyleView']['properties']['name']['$ref'].endswith('/LocalizedText')
    assert 'segments' in models['JobView']['properties'] and 'cost_estimate' in models['JobView']['properties']
    for path in ('/api/v1/jobs/{ident}','/api/v1/assets','/api/v1/assets/{ident}','/api/v1/styles'):
        assert '$ref' in schema['paths'][path]['get']['responses']['200']['content']['application/json']['schema']
        assert schema['paths'][path]['get']['security']==[{'HTTPBearer':[]}]


def test_hub_check_uses_private_machine_file_and_matching_response(tmp_path):
    token=tmp_path/'hub.token'
    token.write_text('PRIVATE_TOKEN\n')
    token.chmod(0o600)
    seen=[]
    def reply(request):
        seen.append(request)
        return httpx.Response(200,json={'subject':'user/alice','campaign_ref':'campaign/alpha','active':True,'role':'gm'})
    check=HubMembership(token_file=token,transport=httpx.MockTransport(reply))
    assert asyncio.run(check({'sub':'user/alice'},'campaign/alpha'))=='gm'
    assert 'PRIVATE_TOKEN' not in str(seen[0].url)
    assert seen[0].headers['authorization']=='Bearer PRIVATE_TOKEN'
    token.chmod(0o644)
    with pytest.raises(JobError,match='hub_unavailable'):
        asyncio.run(check({'sub':'user/alice'},'campaign/alpha'))
    assert len(seen)==1
    token.chmod(0o600)
    with pytest.raises(JobError,match='hub_unavailable'):
        asyncio.run(check({'sub':'user/bob'},'campaign/alpha'))


def test_private_fifo_is_rejected_without_blocking_or_http(tmp_path):
    path=tmp_path/'fifo'
    os.mkfifo(path,0o600)
    def forbidden(request):
        pytest.fail('No HTTP request for a FIFO')
    check=HubMembership(token_file=path,transport=httpx.MockTransport(forbidden))
    started=time.monotonic()
    with pytest.raises(JobError,match='hub_unavailable'):
        asyncio.run(check({'sub':'user/alice'},'campaign/alpha'))
    assert time.monotonic()-started<1


def test_styles_localized_paginated_without_prompt_template(rest):
    client,key,_=rest
    response=client.get('/api/v1/styles?lang=fr&type=battlemap&limit=1',headers=headers(key))
    assert response.status_code==200
    body=response.json()
    assert body['total']==4 and len(body['items'])==1
    assert body['items'][0]['formats']=={'battlemap':[1024,1024]}
    assert body['items'][0]['display_name']==body['items'][0]['name']['fr']
    assert 'prompt_template' not in response.text
    assert client.get('/api/v1/styles?lang=es',headers=headers(key)).status_code==422


@pytest.mark.parametrize('status,body',[(503,{}),(302,{}),(200,{'active':'true'}),(200,{'subject':'user/alice','campaign_ref':'campaign/alpha','active':False,'role':None})])
def test_hub_failure_is_closed_and_nonactive_is_denied(tmp_path,status,body):
    token=tmp_path/'hub.token'
    token.write_text('private')
    token.chmod(0o600)
    check=HubMembership(token_file=token,transport=httpx.MockTransport(lambda r:httpx.Response(status,json=body)))
    if status==200 and body.get('active') is False:
        assert asyncio.run(check({'sub':'user/alice'},'campaign/alpha')) is None
    else:
        with pytest.raises(JobError,match='hub_unavailable'):
            asyncio.run(check({'sub':'user/alice'},'campaign/alpha'))


def hub_like(request):
    """Answer like rpg-hub: a missing campaign_ref query defaults to '' and is echoed as ''."""
    campaign=request.url.params.get('campaign_ref','')
    return httpx.Response(200,json={'subject':request.url.params['subject'],'campaign_ref':campaign,
                                    'active':True,'role':'gm' if campaign else None})


def test_hub_active_check_without_campaign_matches_hub_empty_campaign_ref(tmp_path):
    token=tmp_path/'hub.token'
    token.write_text('PRIVATE_TOKEN')
    token.chmod(0o600)
    seen=[]
    def reply(request):
        seen.append(request)
        return hub_like(request)
    check=HubMembership(token_file=token,transport=httpx.MockTransport(reply))
    # The hub never returns campaign_ref null: '' means "no campaign" (identity-check contract).
    assert asyncio.run(check({'sub':'user/alice'},None))=='active'
    assert seen[0].url.params.get('campaign_ref','')==''
    assert asyncio.run(check({'sub':'user/alice'},'campaign/alpha'))=='gm'


def test_hub_check_strict_token_directory_and_role_contract(tmp_path):
    shared=tmp_path/'shared'
    shared.mkdir()
    shared.chmod(0o770)
    token=shared/'hub.token'
    token.write_text('PRIVATE_TOKEN')
    token.chmod(0o600)
    def forbidden(request):
        pytest.fail('No HTTP request for an insecure token directory')
    with pytest.raises(JobError,match='hub_unavailable'):
        asyncio.run(HubMembership(token_file=token,transport=httpx.MockTransport(forbidden))({'sub':'user/alice'},None))
    shared.chmod(0o700)
    # An active campaign membership without role (or a role without campaign) is a malformed answer.
    for body in ({'subject':'user/alice','campaign_ref':'campaign/alpha','active':True,'role':None},
                 {'subject':'user/alice','campaign_ref':'','active':True,'role':'gm'},
                 {'subject':'user/alice','campaign_ref':None,'active':True,'role':None}):
        campaign=body['campaign_ref'] or None
        check=HubMembership(token_file=token,transport=httpx.MockTransport(lambda r,body=body:httpx.Response(200,json=body)))
        with pytest.raises(JobError,match='hub_unavailable'):
            asyncio.run(check({'sub':'user/alice'},campaign))
    with pytest.raises(ValueError,match='Invalid hub origin'):
        HubMembership('http://hub.test',token)
    assert HubMembership('http://127.0.0.1:9',token,development=True)


def test_failed_job_regeneration_route(rest):
    """ME-12 : la table relance une image de campagne en échec ; la notification est le suivi du nouveau job."""
    client,key,_=rest
    from rpg_media.providers.images import ProviderError
    queue=client.app.state.queue
    original=queue.providers['fake-image']
    class Down(type(original)):
        async def generate(self, request):
            raise ProviderError('provider_unavailable')
    queue.providers['fake-image']=Down()
    machine=headers(key,sub='service/gm-agents',token_use='service',roles=['service'],role='gm',scope='media:generate')
    first=client.post('/api/v1/images',json=image_request(),headers=machine).json()
    asyncio.run(queue.run_one())
    queue.providers['fake-image']=original
    ident=first['id'].removeprefix('job/')
    table=headers(key,sub='service/table',token_use='service',roles=['service'],role='gm',scope='media:generate')
    assert client.post(f'/api/v1/jobs/{ident}/regenerate').status_code==401
    assert client.post(f'/api/v1/jobs/{ident}/regenerate',headers=headers(key,role='gm')).status_code==403
    assert client.post(f'/api/v1/jobs/{ident}/regenerate',
                       headers=headers(key,sub='user/bob',role='player',scope='media:generate')).status_code==404
    # La table nomme la campagne attendue : sans elle 422, une autre campagne 404, sans rien relancer.
    assert client.post(f'/api/v1/jobs/{ident}/regenerate',headers=table).status_code==422
    assert client.post(f'/api/v1/jobs/{ident}/regenerate',headers=table,json={'campaign_ref':'campaign/beta'}).status_code==404
    again=client.post(f'/api/v1/jobs/{ident}/regenerate',headers=table,json={'campaign_ref':'campaign/alpha'})
    assert again.status_code==202 and again.json()['status']=='queued' and again.json()['id']!=first['id']
    assert again.headers['location']=='/api/v1/jobs/'+again.json()['id'].removeprefix('job/')
    assert again.headers['cache-control']=='no-store' and 'PRIVATE_STORY' not in again.text
    failed=client.get('/api/v1/jobs/'+ident,headers=headers(key,sub='user/gm',role='gm')).json()
    assert failed['status']=='failed' and failed['regenerated_by']==again.json()['id']
    asyncio.run(queue.run_one())
    done=client.get(again.headers['location']+'?wait_seconds=1',headers=headers(key,sub='user/gm',role='gm')).json()
    assert done['status']=='done' and len(done['asset_ids'])==1 and 'regenerated_by' not in done
    # Diffusion publique demandée par le MJ : la table révèle l'image prête, mais ne génère toujours rien elle-même.
    asset=done['asset_ids'][0].removeprefix('asset/')
    from uuid import uuid4
    revealed=client.patch(f'/api/v1/assets/{asset}/visibility',headers=table,
                          json={'revealed':True,'operation_id':str(uuid4()),'expected_version':1})
    assert revealed.status_code==200 and revealed.json()['revealed'] is True
    # Elle ne cache jamais rien.
    assert client.patch(f'/api/v1/assets/{asset}/visibility',headers=table,
                        json={'revealed':False,'operation_id':str(uuid4()),'expected_version':2}).status_code==403
    assert client.post('/api/v1/images',json=image_request(),headers=table).status_code==403
    assert '/api/v1/jobs/{ident}/regenerate' in client.get('/api/openapi.json').json()['paths']


def test_anticipated_job_route_priority_and_cancel(rest):
    """CDC Accès rapide aux tables, lot 5 : la préparation anticipée passe devant, et s'annule tant qu'elle attend."""
    from .test_preparation import service
    client,key,_=rest
    machine=service(key)
    prepared=lambda prompt,**extra:{'image':{'type':'portrait','prompt':prompt,'width':64,'height':64},
                                     'provider':'fake-image','universe_ref':'codex:universe/coast',**extra}
    ordinary=client.post('/api/v1/images',json=prepared('Crypt'),headers=machine).json()
    assert ordinary['priority']=='normal'
    ahead=client.post('/api/v1/images',json=prepared('Ambush',priority='anticipated'),headers=machine)
    assert ahead.status_code==202 and ahead.json()['priority']=='anticipated'
    assert client.post('/api/v1/images',json=prepared('Other',priority='urgent'),headers=machine).status_code==422
    # Un joueur ou un MJ ne double pas la file.
    gm=headers(key,sub='user/gm',role='gm',scope='media:generate')
    assert client.post('/api/v1/images',json=image_request(priority='anticipated'),headers=gm).status_code==403
    ident=ahead.json()['id'].removeprefix('job/')
    assert client.post(f'/api/v1/jobs/{ident}/cancel').status_code==401
    assert client.post(f'/api/v1/jobs/{ident}/cancel',headers=service(key,scope=['media:read'])).status_code==403
    assert client.post(f'/api/v1/jobs/{ident}/cancel',headers=gm).status_code==404  # seul le demandeur annule
    cancelled=client.post(f'/api/v1/jobs/{ident}/cancel',headers=machine)
    assert cancelled.status_code==200 and cancelled.json()['status']=='failed' and cancelled.json()['error_code']=='cancelled'
    assert cancelled.headers['cache-control']=='no-store'
    plain=ordinary['id'].removeprefix('job/')
    refused=client.post(f'/api/v1/jobs/{plain}/cancel',headers=machine)
    assert refused.status_code==422 and refused.json()['error']['details'][0]['code']=='not_cancellable'
