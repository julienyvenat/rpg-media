import asyncio
import os
import base64
from decimal import Decimal
import io
import json

from cryptography.fernet import Fernet
import httpx
from PIL import Image
import pytest
from sqlalchemy import text
from sqlmodel import Session, select

from tests.test_rest import rest
from tests.test_storage import settings, png, metadata
from rpg_media.core.jobs import CampaignPolicyPatch, Generation, JobError, JobQueue
from rpg_media.core.personal import PersonalInput, PersonalModel, PersonalReservation, credential_cipher
from rpg_media.providers.registry import ProviderRegistry
from rpg_media.providers.images import ProviderError
from tests.test_jobs import membership, principal
from rpg_media.config import Settings
from rpg_media.core.storage import AssetStore


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def personal_queue(tmp_path, monkeypatch):
    key_file = tmp_path / 'master.key'
    key_file.write_bytes(Fernet.generate_key())
    key_file.chmod(0o600)
    monkeypatch.setenv('MEDIA_CREDENTIAL_KEY_FILE', str(key_file))
    store = AssetStore(Settings(tmp_path, 'sqlite:///' + str(tmp_path / 'media.sqlite')))
    queue = JobQueue(store, ProviderRegistry(), membership=membership)
    picture = io.BytesIO()
    Image.new('RGB', (64,64)).save(picture, format='PNG')
    queue.calls = []
    queue.price = '0.25'
    queue.native_limit = Decimal('1')
    queue.native_remaining = Decimal('1')
    queue.unknown = False
    def handle(request):
        queue.calls.append((request.method, request.url.path))
        if request.url.path.endswith('/models'):
            return httpx.Response(200, json={'data':[{'id':'paid/image', 'architecture':{'output_modalities':['image']}}]})
        if request.url.path.endswith('/key'):
            assert request.headers['Authorization'] == 'Bearer fictional-private-key'
            return httpx.Response(200, json={'data':{'limit':str(queue.native_limit), 'limit_remaining':str(queue.native_remaining)}})
        if request.url.path.endswith('/images'):
            queue.native_remaining -= Decimal(queue.price)
            return httpx.Response(200,json={'data':[{'b64_json':base64.b64encode(b'bad image' if getattr(queue,'invalid',False) else picture.getvalue()).decode()}],
                'usage':{} if queue.unknown else {'cost':queue.price}})
        raise AssertionError(request.url)
    queue.personal_transport = httpx.MockTransport(handle)
    # FIP-9 : la clé OpenRouter du membre vient du hub, chiffrée avec la clé maître partagée, jamais saisie ici.
    hub_cipher = credential_cipher()
    queue.hub_calls, queue.hub_missing = [], set()

    async def hub_key(owner_sub):
        queue.hub_calls.append(owner_sub)
        if owner_sub in queue.hub_missing:
            raise JobError('personal_key_missing')
        return hub_cipher.encrypt(b'fictional-private-key').decode()
    queue.hub_key = hub_key
    yield queue
    store.close()


def create(queue, budget='1'):
    return run(queue.save_personal(PersonalInput(kind='image', model='paid/image',budget_usd=budget),principal()))


def generation(profile, prompt='Dragon'):
    return Generation(provider='openrouter-image',personal_model_id=profile['id'],campaign_ref='campaign/alpha',
        image={'type':'portrait','prompt':prompt,'width':64,'height':64})


def test_owner_encryption_optin_and_paid_platform_zero(personal_queue):
    q = personal_queue
    profile = create(q)
    assert 'key' not in json.dumps(profile)
    with Session(q.store.engine) as session:
        row=session.get(PersonalModel,profile['id'])
        assert 'fictional' not in row.ciphertext
    for identity in (principal('user/bob'), principal('service/table',service=True)):
        with pytest.raises(JobError,match='forbidden'):
            run(q.submit(generation(profile),identity))
        with pytest.raises(JobError,match='forbidden'):
            run(q.delete_personal(profile['id'],identity))
    with pytest.raises(JobError,match='provider_unavailable'):
        run(q.submit(generation(profile).model_copy(update={'personal_model_id':None}),principal()))
    job=run(q.submit(generation(profile),principal()))
    assert 'fictional-private-key' not in json.dumps(job.request)
    run(q.run_one())
    done=q.get(job.id.removeprefix('job/'),principal())
    assert done.status=='done'
    with Session(q.store.engine) as session:
        ledger=session.get(PersonalReservation,job.id)
        assert ledger.actual_usd=='0.25' and ledger.status=='settled'
    assert q.limits.global_eur==0


def test_revocation_before_worker_and_rotation_cache(personal_queue):
    q=personal_queue; profile=create(q)
    job=run(q.submit(generation(profile),principal()))
    run(q.delete_personal(profile['id'],principal()))
    run(q.run_one())
    done=q.get(job.id.removeprefix('job/'),principal())
    assert done.error_code=='personal_model_revoked'
    assert not any(method=='POST' for method,path in q.calls)
    with Session(q.store.engine) as session:
        assert session.get(PersonalReservation,job.id).status=='settled'
    updated=run(q.save_personal(PersonalInput(kind='image',model='paid/image',budget_usd='1'),principal(),profile['id']))
    assert updated['version']==3
    assert run(q.submit(generation(updated),principal())).id!=job.id


def test_ambiguous_call_keeps_full_reservation_and_no_retry(personal_queue):
    q=personal_queue; profile=create(q);q.unknown=True
    job=run(q.submit(generation(profile),principal()))
    run(q.run_one())
    assert q.get(job.id.removeprefix('job/'),principal()).error_code=='cost_unknown'
    with Session(q.store.engine) as session:
        ledger=session.get(PersonalReservation,job.id)
        assert ledger.status=='reserved' and ledger.reserved_usd=='1'
    with pytest.raises(JobError,match='personal_budget_reserved'):
        run(q.submit(generation(profile,'Different'),principal()))
    assert sum(method=='POST' for method,path in q.calls)==1


def test_overrun_records_true_cost_and_suppresses_asset(personal_queue):
    q=personal_queue;q.native_limit=q.native_remaining=Decimal('0.1');profile=create(q,budget='0.1')
    job=run(q.submit(generation(profile),principal()));run(q.run_one())
    done=q.get(job.id.removeprefix('job/'),principal())
    assert done.error_code=='personal_budget_exceeded' and done.asset_ids==[]
    with Session(q.store.engine) as session:
        ledger=session.get(PersonalReservation,job.id)
        assert ledger.actual_usd=='0.25' and ledger.status=='settled'
    with pytest.raises(JobError,match='personal_budget_exceeded'):
        run(q.submit(generation(profile,'Other'),principal()))


def test_private_master_key_modes_and_disabled_free_health(tmp_path,monkeypatch):
    file=tmp_path/'key';file.write_bytes(Fernet.generate_key());file.chmod(0o644)
    monkeypatch.setenv('MEDIA_CREDENTIAL_KEY_FILE',str(file));assert credential_cipher() is None
    file.chmod(0o600);assert credential_cipher() is not None
    link=tmp_path/'link';link.symlink_to(file)
    monkeypatch.setenv('MEDIA_CREDENTIAL_KEY_FILE',str(link));assert credential_cipher() is None
    monkeypatch.delenv('MEDIA_CREDENTIAL_KEY_FILE')
    assert credential_cipher() is None


def test_master_key_refused_in_group_writable_dir_or_wrong_owner(tmp_path,monkeypatch):
    shared=tmp_path/'shared';shared.mkdir();shared.chmod(0o770)
    file=shared/'key';file.write_bytes(Fernet.generate_key());file.chmod(0o600)
    monkeypatch.setenv('MEDIA_CREDENTIAL_KEY_FILE',str(file))
    try:
        assert credential_cipher() is None  # parent directory writable by group
        shared.chmod(0o700)
        assert credential_cipher() is not None
        # wrong owner: the file is no longer owned by the effective uid
        monkeypatch.setattr(os,'geteuid',lambda:os.getuid()+12345)
        assert credential_cipher() is None
    finally:
        shared.chmod(0o700)


def test_existing_campaign_table_additive_migration(tmp_path):
    store=AssetStore(Settings(tmp_path,'sqlite:///'+str(tmp_path/'old.sqlite')))
    with store.engine.begin() as connection:
        connection.execute(text('DROP TABLE campaignmediapolicy'))
        connection.execute(text('CREATE TABLE campaignmediapolicy (campaign_ref VARCHAR PRIMARY KEY, responsible_sub VARCHAR, image_model VARCHAR)'))
        connection.execute(text("INSERT INTO campaignmediapolicy VALUES ('campaign/alpha','user/alice','old/model')"))
    queue=JobQueue(store,{},membership=membership)
    assert queue.image_policy('campaign/alpha').image_model=='old/model'
    assert queue.image_policy('campaign/alpha').speech_model is None
    store.close()


def test_paid_speech_segments_receipt_and_revoke_before_post(personal_queue):
    from pathlib import Path
    q=personal_queue
    audio=Path(__file__).with_name('fixtures').joinpath('silence.mp3').read_bytes()
    calls=[]
    def handle(request):
        calls.append((request.method,request.url.path))
        if request.url.path.endswith('/models'):
            return httpx.Response(200,json={'data':[{'id':'paid/speech','architecture':{'output_modalities':['speech']},
                'pricing':{'prompt':'1','completion':'1','request':'0'}}]})
        if request.url.path.endswith('/key'):
            return httpx.Response(200,json={'data':{'limit':'1','limit_remaining':str(Decimal('1')-Decimal('0.1')*sum(method=='POST' for method,path in calls))}})
        if request.url.path.endswith('/audio/speech'):
            return httpx.Response(200,headers={'content-type':'audio/mpeg','x-generation-id':'receipt-1'},content=audio)
        if request.url.path.endswith('/generation'):
            return httpx.Response(200,json={'data':{'id':'receipt-1','model':'paid/speech','total_cost':'0.1'}})
        raise AssertionError(request.url)
    q.personal_transport=httpx.MockTransport(handle)
    profile=run(q.save_personal(PersonalInput(kind='speech',model='paid/speech',budget_usd='1'),principal()))
    request=Generation(provider='openrouter-speech',personal_model_id=profile['id'],campaign_ref='campaign/alpha',
        speech={'text':'Bonjour. '*600})
    job=run(q.submit(request,principal()));run(q.run_one())
    assert q.get(job.id.removeprefix('job/'),principal()).status=='done'
    with Session(q.store.engine) as session:
        assert Decimal(session.get(PersonalReservation,job.id).actual_usd)==Decimal('0.2')
    assert sum(method=='POST' for method,path in calls)==2


def test_operator_key_cannot_become_personal(personal_queue,monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY','fictional-private-key')
    with pytest.raises(JobError,match='operator_key_forbidden'):
        create(personal_queue)
    assert personal_queue.calls==[]


def test_personal_rest_mcp_equivalence_and_write_only_schema(rest,personal_queue):
    from tests.test_rest import headers
    from tests.test_mcp import tool
    client,key,_=rest
    queue=client.app.state.queue
    queue.cipher=personal_queue.cipher
    queue.personal_transport=personal_queue.personal_transport
    queue.hub_key=personal_queue.hub_key
    body={'kind':'image','model':'paid/image','budget_usd':'1'}
    assert client.post('/api/v1/personal-models',json={**body,'api_key':'fictional-private-key'},
                       headers=headers(key,scope='media:generate')).status_code==422  # plus de saisie séparée
    auth=headers(key,scope='media:generate')
    read_auth=headers(key)
    response=client.post('/api/v1/personal-models',json=body,headers=auth)
    assert response.status_code==201
    ident=response.json()['id']
    assert 'fictional' not in response.text
    assert 'api_key' not in response.json()
    schema=client.get('/api/openapi.json').json()['components']['schemas']['PersonalInput']
    assert 'api_key' not in schema['properties']
    result=tool(client,'list_personal_models',{},read_auth)
    assert result['structuredContent']==client.get('/api/v1/personal-models',headers=read_auth).json()
    assert tool(client,'delete_personal_model',{'ident':ident},auth)['structuredContent']=={'id':ident,'active':False}


def test_known_charge_recorded_even_invalid_image(personal_queue):
    q=personal_queue;profile=create(q);q.invalid=True
    job=run(q.submit(generation(profile),principal()));run(q.run_one())
    assert q.get(job.id.removeprefix('job/'),principal()).status=='failed'
    with Session(q.store.engine) as session:
        ledger=session.get(PersonalReservation,job.id)
        assert ledger.actual_usd=='0.25' and ledger.status=='settled'


def test_revoke_during_preflight_blocks_first_paid_post(personal_queue):
    q=personal_queue;profile=create(q);job=run(q.submit(generation(profile),principal()))
    old=q.personal_transport.handler
    async def scenario():
        started=asyncio.Event();resume=asyncio.Event();models=0
        async def handler(request):
            nonlocal models
            if request.url.path.endswith('/models'):
                models+=1
                if models==3:
                    started.set()
                    await resume.wait()
            return old(request)
        q.personal_transport=httpx.MockTransport(handler)
        worker=asyncio.create_task(q.run_one())
        await asyncio.wait_for(started.wait(),3)
        await q.delete_personal(profile['id'],principal())
        resume.set()
        await worker
    run(scenario())
    assert not any(method=='POST' for method,path in q.calls)
    with Session(q.store.engine) as session:
        ledger=session.get(PersonalReservation,job.id)
        assert ledger.status=='settled' and ledger.actual_usd=='0'


def test_free_speech_policy_snapshot_and_worker_allowlist(personal_queue):
    from pathlib import Path
    from rpg_media.providers.openrouter_speech import OpenRouterSpeechProvider
    from rpg_media.providers.registry import speech_provider_key
    q=personal_queue;audio=Path(__file__).with_name('fixtures').joinpath('silence.mp3').read_bytes()
    def handler(request):
        if request.url.path.endswith('/models'):
            return httpx.Response(200,json={'data':[{'id':name,'architecture':{'output_modalities':['speech']},
                'pricing':{'prompt':'0','completion':'0','request':'0'}} for name in ('free/a','free/b')]})
        if request.url.path.endswith('/key'):
            return httpx.Response(200,json={'data':{'limit':0}})
        if request.url.path.endswith('/audio/speech'):
            return httpx.Response(200,headers={'content-type':'audio/mpeg','x-generation-id':'free-receipt'},content=audio)
        model='free/a'
        return httpx.Response(200,json={'data':{'id':'free-receipt','model':model,'total_cost':'0'}})
    transport=httpx.MockTransport(handler)
    q.providers=ProviderRegistry({speech_provider_key(name):OpenRouterSpeechProvider(api_key='free-key',model=name,transport=transport)
        for name in ('free/a','free/b')},speech_models=('free/a','free/b'),default_speech_model='free/a')
    request=Generation(provider='openrouter-speech',campaign_ref='campaign/alpha',speech={'text':'Bonjour'})
    job=run(q.submit(request,principal()))
    policy=run(q.patch_policy('campaign/alpha',CampaignPolicyPatch(speech_model='free/b'),principal()))
    assert policy['effective_speech_model']=='free/b' and job.request['model']=='free/a'
    run(q.run_one())
    assert q.get(job.id.removeprefix('job/'),principal()).status=='done'
    second=run(q.submit(request,principal()))
    assert second.request['model']=='free/b' and second.id!=job.id
    q.providers.speech_models=('free/a',)
    run(q.run_one())
    assert q.get(second.id.removeprefix('job/'),principal()).error_code=='model_not_approved'


@pytest.mark.parametrize('failure', ['unknown_second_receipt', 'revoke_after_first', 'invalid_audio', 'finish_error'])
def test_paid_voice_failure_preserves_known_cost_and_reservation(personal_queue,failure):
    from pathlib import Path
    q=personal_queue;audio=Path(__file__).with_name('fixtures').joinpath('silence.mp3').read_bytes()
    posts=0;profile_id=None
    def handle(request):
        nonlocal posts
        if request.url.path.endswith('/models'):
            return httpx.Response(200,json={'data':[{'id':'paid/speech','architecture':{'output_modalities':['speech']},
                'pricing':{'prompt':'1','completion':'1','request':'0'}}]})
        if request.url.path.endswith('/key'):
            return httpx.Response(200,json={'data':{'limit':'1','limit_remaining':str(Decimal('1')-Decimal('0.1')*posts)}})
        if request.url.path.endswith('/audio/speech'):
            posts+=1
            return httpx.Response(200,headers={'content-type':'audio/mpeg','x-generation-id':f'receipt-{posts}'},
                content=b'bad audio' if failure=='invalid_audio' else audio)
        if failure=='revoke_after_first':
            with Session(q.store.engine) as session:
                profile=session.get(PersonalModel,profile_id);profile.active=False;profile.version+=1
                session.add(profile);session.commit()
        return httpx.Response(200,json={'data':{'id':f'receipt-{posts}','model':'paid/speech',
            'total_cost':None if failure=='unknown_second_receipt' and posts==2 else '0.4' if failure=='finish_error' else '0.1',
            'finish_reason':'error' if failure=='finish_error' else 'stop'}})
    q.personal_transport=httpx.MockTransport(handle)
    profile=run(q.save_personal(PersonalInput(kind='speech',model='paid/speech',budget_usd='1'),principal()))
    profile_id=profile['id']
    job=run(q.submit(Generation(provider='openrouter-speech',personal_model_id=profile_id,campaign_ref='campaign/alpha',
        speech={'text':'Bonjour. '*600}),principal()))
    run(q.run_one())
    done=q.get(job.id.removeprefix('job/'),principal())
    assert done.status=='failed' and done.asset_ids==[]
    with Session(q.store.engine) as session:
        ledger=session.get(PersonalReservation,job.id)
        assert ledger.actual_usd==('0.4' if failure=='finish_error' else '0.1')
        assert ledger.status==('reserved' if failure=='unknown_second_receipt' else 'settled')
    assert posts==(2 if failure=='unknown_second_receipt' else 1)


@pytest.mark.parametrize('limit,remaining', [('10','0.1'),('0.1','0.2')])
def test_personal_native_cap_cannot_exceed_explicit_budget(personal_queue,limit,remaining):
    q=personal_queue;q.native_limit=Decimal(limit);q.native_remaining=Decimal(remaining)
    with pytest.raises(ProviderError,match='personal_key_limit_exceeded'):
        create(q,budget='0.1')
    assert not any(method=='POST' for method,path in q.calls)
    with Session(q.store.engine) as session:
        assert not session.exec(select(PersonalModel)).all()


def test_changed_native_cap_before_send_blocks_post(personal_queue):
    q=personal_queue;profile=create(q);job=run(q.submit(generation(profile),principal()))
    old=q.personal_transport.handler;keys=0
    def handler(request):
        nonlocal keys
        if request.url.path.endswith('/key'):
            keys+=1
            if keys==3:
                q.native_limit=Decimal('10')
        return old(request)
    q.personal_transport=httpx.MockTransport(handler)
    run(q.run_one())
    done=q.get(job.id.removeprefix('job/'),principal())
    assert done.error_code=='personal_key_limit_exceeded'
    assert not any(method=='POST' for method,path in q.calls)
    with Session(q.store.engine) as session:
        assert session.get(PersonalReservation,job.id).status=='settled'


def test_native_credit_reset_cannot_bypass_remaining_budget(personal_queue):
    q=personal_queue;profile=create(q)
    job=run(q.submit(generation(profile),principal()));run(q.run_one())
    assert q.get(job.id.removeprefix('job/'),principal()).status=='done'
    q.native_remaining=Decimal('1')
    with pytest.raises(ProviderError,match='personal_key_limit_exceeded'):
        run(q.submit(generation(profile,'Next job'),principal()))
    assert sum(method=='POST' for method,path in q.calls)==1


def test_exclusion_during_personal_submission_catalogue_releases_everything(personal_queue):
    from rpg_media.core.models import Job
    q=personal_queue;profile=create(q);old=q.personal_transport.handler;excluded=False
    async def current(identity,campaign):
        return None if excluded and campaign else await membership(identity,campaign)
    def handler(request):
        nonlocal excluded
        if request.url.path.endswith('/models'):
            excluded=True
        return old(request)
    q.personal_transport=httpx.MockTransport(handler);q.membership=current
    with pytest.raises(JobError,match='forbidden'):
        run(q.submit(generation(profile),principal()))
    with Session(q.store.engine) as session:
        assert not session.exec(select(Job)).all()
        assert not session.exec(select(PersonalReservation)).all()
    assert not any(method=='POST' for method,path in q.calls)


@pytest.mark.parametrize('kind',['image','speech'])
def test_free_exclusion_during_catalogue_blocks_post_without_global_callback(personal_queue,kind):
    from rpg_media.providers.images import OpenRouterImageProvider
    from rpg_media.providers.openrouter_speech import OpenRouterSpeechProvider
    from rpg_media.providers.registry import image_provider_key, speech_provider_key
    q=personal_queue;excluded=False;posts=[]
    async def current(identity,campaign):
        return None if excluded and campaign else await membership(identity,campaign)
    def handler(request):
        nonlocal excluded
        if request.method=='POST':
            posts.append(request)
            pytest.fail('Excluded account must never send a provider POST')
        if request.url.path.endswith('/models'):
            excluded=True
            return httpx.Response(200,json={'data':[{'id':'free/model','architecture':{'output_modalities':[kind if kind=='image' else 'speech']},
                'pricing':{'prompt':'0','completion':'0','request':'0','image':'0'}}]})
        return httpx.Response(200,json={'data':{'limit':0}})
    transport=httpx.MockTransport(handler)
    cls=OpenRouterImageProvider if kind=='image' else OpenRouterSpeechProvider
    provider=cls(api_key='free-key',model='free/model',transport=transport)
    key=(image_provider_key if kind=='image' else speech_provider_key)('free/model')
    q.providers=ProviderRegistry({key:provider},image_models=('free/model',),default_image_model='free/model',
        speech_models=('free/model',),default_speech_model='free/model')
    q.membership=current
    body={'image':{'type':'portrait','prompt':'Dragon','width':64,'height':64}} if kind=='image' else {'speech':{'text':'Bonjour'}}
    job=run(q.submit(Generation(provider='openrouter-'+kind,campaign_ref='campaign/alpha',**body),principal()))
    run(q.run_one())
    assert q.get(job.id.removeprefix('job/'),principal()).error_code=='forbidden'
    assert posts==[] and getattr(provider,'before_send',None) is None


@pytest.mark.parametrize('parameters',[{}, {'payer':'personal'}])
def test_paid_asset_cost_private_to_owner_across_rest_mcp(rest,png,parameters):
    from tests.test_storage import headers
    from tests.test_mcp import tool
    client,key,_=rest
    asset=client.app.state.store.create(png,**metadata(cost_currency='USD',generation_parameters=parameters))
    ident=asset.id.removeprefix('asset/')
    from uuid import uuid4
    published=client.patch('/api/v1/assets/'+ident+'/visibility',headers=headers(key,sub='user/gm',role='gm',scope='media:generate'),
        json={'revealed':True,'operation_id':str(uuid4()),'expected_version':1})
    assert published.status_code==200
    owner=client.get('/api/v1/assets/'+ident,headers=headers(key)).json()
    assert owner['cost_amount']=='0.125000' and owner['cost_status']=='known'
    for auth in (headers(key,sub='user/bob',role='gm'),headers(key,sub='service/table',role='gm',token_use='service',roles=['service'])):
        response=client.get('/api/v1/assets/'+ident,headers=auth)
        assert response.status_code==200
        assert response.json()['cost_amount'] is None and response.json()['cost_status']=='private'
        listing=client.get('/api/v1/assets',headers=auth).json()
        assert listing['items'][0]['cost_amount'] is None
        result=tool(client,'get_asset',{'ident':ident},auth)
        assert result['structuredContent']['cost_amount'] is None and result['structuredContent']['cost_status']=='private'


def test_campaign_check_follows_final_personal_account_check(personal_queue):
    q=personal_queue;profile=create(q);job=run(q.submit(generation(profile),principal()))
    old=q.personal_transport.handler;keys=0;armed=False;excluded=False
    def handler(request):
        nonlocal keys,armed
        if request.url.path.endswith('/key'):
            keys+=1
            if keys==3:
                armed=True
        return old(request)
    async def current(identity,campaign):
        nonlocal excluded
        if armed and campaign is None:
            excluded=True
        return None if excluded and campaign else await membership(identity,campaign)
    q.personal_transport=httpx.MockTransport(handler);q.membership=current
    run(q.run_one())
    assert q.get(job.id.removeprefix('job/'),principal()).error_code=='forbidden'
    assert not any(method=='POST' for method,path in q.calls)


@pytest.mark.parametrize('first_final',[False,True])
def test_pending_receipt_retains_reservation_and_private_observation(personal_queue,first_final):
    from pathlib import Path
    q=personal_queue;audio=Path(__file__).with_name('fixtures').joinpath('silence.mp3').read_bytes();posts=0
    def handle(request):
        nonlocal posts
        if request.url.path.endswith('/models'):
            return httpx.Response(200,json={'data':[{'id':'paid/speech','architecture':{'output_modalities':['speech']},
                'pricing':{'prompt':'1','completion':'1','request':'0'}}]})
        if request.url.path.endswith('/key'):
            remaining=Decimal('1')-(Decimal('0.2') if first_final and posts else Decimal('0'))
            return httpx.Response(200,json={'data':{'limit':'1','limit_remaining':str(remaining)}})
        if request.url.path.endswith('/audio/speech'):
            posts+=1
            return httpx.Response(200,headers={'content-type':'audio/mpeg','x-generation-id':f'receipt-{posts}'},content=audio)
        terminal=first_final and posts==1
        return httpx.Response(200,json={'data':{'id':f'receipt-{posts}','model':'paid/speech',
            'total_cost':'0.2' if terminal else '0.1','finish_reason':'stop' if terminal else None}})
    q.personal_transport=httpx.MockTransport(handle)
    profile=run(q.save_personal(PersonalInput(kind='speech',model='paid/speech',budget_usd='1'),principal()))
    request=Generation(provider='openrouter-speech',personal_model_id=profile['id'],campaign_ref='campaign/alpha',
        speech={'text':'Bonjour. '*600 if first_final else 'Bonjour.'})
    job=run(q.submit(request,principal()));run(q.run_one())
    done=q.get(job.id.removeprefix('job/'),principal())
    assert done.status=='failed' and done.error_code=='cost_unknown' and done.asset_ids==[]
    with Session(q.store.engine) as session:
        ledger=session.get(PersonalReservation,job.id)
        assert ledger.status=='reserved' and ledger.reserved_usd=='1'
        assert ledger.actual_usd==('0.2' if first_final else None)
        assert ledger.observed_usd==('0.3' if first_final else '0.1')
        assert session.get(PersonalModel,profile['id']).budget_usd=='1'
    followup=request.model_copy(update={'speech':request.speech.model_copy(update={'text':'Another request'})})
    with pytest.raises(JobError,match='personal_budget_reserved'):
        run(q.submit(followup,principal()))
    assert posts==(2 if first_final else 1)


def test_old_personal_ledger_observation_migration_preserves_final_cost(tmp_path):
    store=AssetStore(Settings(tmp_path,'sqlite:///'+str(tmp_path/'old-ledger.sqlite')))
    with store.engine.begin() as connection:
        connection.execute(text('DROP TABLE personalreservation'))
        connection.execute(text('CREATE TABLE personalreservation (job_id VARCHAR PRIMARY KEY, profile_id VARCHAR, reserved_usd VARCHAR, actual_usd VARCHAR, status VARCHAR)'))
        connection.execute(text("INSERT INTO personalreservation VALUES ('job/legacy','profile/legacy','1','0.2','reserved')"))
    JobQueue(store,{},membership=membership)
    with Session(store.engine) as session:
        ledger=session.get(PersonalReservation,'job/legacy')
        assert ledger.actual_usd=='0.2' and ledger.reserved_usd=='1' and ledger.observed_usd is None
    store.close()


def _key_file(tmp_path, monkeypatch):
    directory = tmp_path / 'creds'
    directory.mkdir()
    directory.chmod(0o700)
    key = Fernet.generate_key()
    key_file = directory / 'master.key'
    key_file.write_bytes(key)
    key_file.chmod(0o600)
    monkeypatch.setenv('MEDIA_CREDENTIAL_KEY_FILE', str(key_file))
    return directory, key


def _warnings(caplog):
    return [r for r in caplog.records if r.levelname == 'WARNING' and r.name == 'rpg_media.core.personal']


def test_credential_cipher_valid_key_no_warning(tmp_path, monkeypatch, caplog):
    _key_file(tmp_path, monkeypatch)
    with caplog.at_level('DEBUG'):
        assert credential_cipher() is not None
    assert not _warnings(caplog)


def test_credential_cipher_logs_group_writable_parent(tmp_path, monkeypatch, caplog):
    directory, key = _key_file(tmp_path, monkeypatch)
    directory.chmod(0o770)
    with caplog.at_level('DEBUG'):
        assert credential_cipher() is None
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert 'PrivateFileError' in caplog.text and 'insecure' in caplog.text
    assert key.decode() not in caplog.text


def test_credential_cipher_logs_wrong_owner(tmp_path, monkeypatch, caplog):
    _, key = _key_file(tmp_path, monkeypatch)
    monkeypatch.setattr(os, 'geteuid', lambda: os.stat(tmp_path).st_uid + 12345)
    with caplog.at_level('DEBUG'):
        assert credential_cipher() is None
    assert len(_warnings(caplog)) == 1
    assert 'insecure' in caplog.text
    assert key.decode() not in caplog.text


def test_credential_cipher_missing_file_is_silent(tmp_path, monkeypatch, caplog):
    directory, _ = _key_file(tmp_path, monkeypatch)
    (directory / 'master.key').unlink()
    with caplog.at_level('DEBUG'):
        assert credential_cipher() is None
    assert not _warnings(caplog)


def test_credential_cipher_invalid_key_logs_without_content(tmp_path, monkeypatch, caplog):
    directory, _ = _key_file(tmp_path, monkeypatch)
    (directory / 'master.key').write_bytes(b'not-a-fernet-key-SECRET')
    with caplog.at_level('DEBUG'):
        assert credential_cipher() is None
    assert len(_warnings(caplog)) == 1
    assert 'SECRET' not in caplog.text
