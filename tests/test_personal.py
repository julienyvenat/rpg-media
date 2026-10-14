import asyncio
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
from tests.test_storage import settings
from rpg_media.core.jobs import CampaignPolicyPatch, Generation, JobError, JobQueue
from rpg_media.core.personal import PersonalInput, PersonalModel, PersonalReservation, credential_cipher
from rpg_media.providers.registry import ProviderRegistry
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
    queue.unknown = False
    def handle(request):
        queue.calls.append((request.method, request.url.path))
        if request.url.path.endswith('/models'):
            return httpx.Response(200, json={'data':[{'id':'paid/image', 'architecture':{'output_modalities':['image']}}]})
        if request.url.path.endswith('/key'):
            assert request.headers['Authorization'] == 'Bearer fictional-private-key'
            return httpx.Response(200, json={'data':{'limit':10, 'limit_remaining':10}})
        if request.url.path.endswith('/images'):
            return httpx.Response(200,json={'data':[{'b64_json':base64.b64encode(b'bad image' if getattr(queue,'invalid',False) else picture.getvalue()).decode()}],
                'usage':{} if queue.unknown else {'cost':queue.price}})
        raise AssertionError(request.url)
    queue.personal_transport = httpx.MockTransport(handle)
    yield queue
    store.close()


def create(queue, budget='1'):
    return run(queue.save_personal(PersonalInput(kind='image', model='paid/image',api_key='fictional-private-key',budget_usd=budget),principal()))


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
    updated=run(q.save_personal(PersonalInput(kind='image',model='paid/image',api_key='fictional-private-key',budget_usd='1'),principal(),profile['id']))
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
    q=personal_queue;profile=create(q,budget='0.1')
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
            return httpx.Response(200,json={'data':{'limit':5,'limit_remaining':5}})
        if request.url.path.endswith('/audio/speech'):
            return httpx.Response(200,headers={'content-type':'audio/mpeg','x-generation-id':'receipt-1'},content=audio)
        if request.url.path.endswith('/generation'):
            return httpx.Response(200,json={'data':{'id':'receipt-1','model':'paid/speech','total_cost':'0.1'}})
        raise AssertionError(request.url)
    q.personal_transport=httpx.MockTransport(handle)
    profile=run(q.save_personal(PersonalInput(kind='speech',model='paid/speech',api_key='fictional-private-key',budget_usd='1'),principal()))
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
    body={'kind':'image','model':'paid/image','api_key':'fictional-private-key','budget_usd':'1'}
    auth=headers(key,scope='media:generate')
    read_auth=headers(key)
    response=client.post('/api/v1/personal-models',json=body,headers=auth)
    assert response.status_code==201
    ident=response.json()['id']
    assert 'fictional' not in response.text
    assert 'api_key' not in response.json()
    schema=client.get('/api/openapi.json').json()['components']['schemas']['PersonalInput']
    assert schema['properties']['api_key']['writeOnly'] is True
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


@pytest.mark.parametrize('failure', ['unknown_second_receipt', 'revoke_after_first', 'invalid_audio'])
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
            return httpx.Response(200,json={'data':{'limit':5,'limit_remaining':5}})
        if request.url.path.endswith('/audio/speech'):
            posts+=1
            return httpx.Response(200,headers={'content-type':'audio/mpeg','x-generation-id':f'receipt-{posts}'},
                content=b'bad audio' if failure=='invalid_audio' else audio)
        if failure=='revoke_after_first':
            with Session(q.store.engine) as session:
                profile=session.get(PersonalModel,profile_id);profile.active=False;profile.version+=1
                session.add(profile);session.commit()
        return httpx.Response(200,json={'data':{'id':f'receipt-{posts}','model':'paid/speech',
            'total_cost':None if failure=='unknown_second_receipt' and posts==2 else '0.1'}})
    q.personal_transport=httpx.MockTransport(handle)
    profile=run(q.save_personal(PersonalInput(kind='speech',model='paid/speech',api_key='fictional-private-key',budget_usd='1'),principal()))
    profile_id=profile['id']
    job=run(q.submit(Generation(provider='openrouter-speech',personal_model_id=profile_id,campaign_ref='campaign/alpha',
        speech={'text':'Bonjour. '*600}),principal()))
    run(q.run_one())
    done=q.get(job.id.removeprefix('job/'),principal())
    assert done.status=='failed' and done.asset_ids==[]
    with Session(q.store.engine) as session:
        ledger=session.get(PersonalReservation,job.id)
        assert ledger.actual_usd=='0.1'
        assert ledger.status==('reserved' if failure=='unknown_second_receipt' else 'settled')
    assert posts==(2 if failure=='unknown_second_receipt' else 1)
