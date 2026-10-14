import asyncio
from decimal import Decimal
import httpx
import pytest
from sqlmodel import Session
from tests.test_personal import personal_queue, create, generation, run
from tests.test_jobs import principal
from rpg_media.core.jobs import Generation, JobError
from rpg_media.core.personal import PersonalInput, PersonalReservation


def test_native_cap_above_authorized_budget_is_rejected(personal_queue):
    q = personal_queue
    old_handler = q.personal_transport.handler
    def handler(req):
        if req.url.path.endswith('/key'):
            return httpx.Response(200, json={'data':{'limit':10,'limit_remaining':10}})
        return old_handler(req)
    q.personal_transport = httpx.MockTransport(handler)
    with pytest.raises(Exception, match='limit|budget|cap'):
        create(q, budget='0.1')


def test_known_charge_on_incomplete_voice_receipt_is_accounted(personal_queue):
    q = personal_queue
    def handler(req):
        if req.url.path.endswith('/models'):
            return httpx.Response(200, json={'data':[{'id':'paid/voice','architecture':{'output_modalities':['speech']},'pricing':{'prompt':'1','completion':'1','request':'0'}}]})
        if req.url.path.endswith('/key'):
            return httpx.Response(200, json={'data':{'limit':1,'limit_remaining':1}})
        if req.method == 'POST':
            return httpx.Response(200, content=b'not audio', headers={'content-type':'audio/mpeg','x-generation-id':'gen-error'})
        return httpx.Response(200, json={'data':{'id':'gen-error','model':'paid/voice','finish_reason':'error','total_cost':'0.4'}})
    q.personal_transport = httpx.MockTransport(handler)
    profile = run(q.save_personal(PersonalInput(kind='speech',model='paid/voice',api_key='private-key',budget_usd='1'),principal()))
    job = run(q.submit(Generation(provider='openrouter-speech',personal_model_id=profile['id'],campaign_ref='campaign/alpha',speech={'text':'Bonjour'}),principal()))
    run(q.run_one())
    with Session(q.store.engine) as session:
        record = session.get(PersonalReservation,job.id)
        assert Decimal(record.actual_usd or '0') == Decimal('0.4')


def test_paid_submit_rechecks_membership_after_catalogue(personal_queue):
    q = personal_queue
    profile = create(q)
    old_handler = q.personal_transport.handler
    excluded = False
    async def membership(identity, campaign):
        if campaign and excluded:
            return None
        return identity['campaigns'].get(campaign) if campaign else 'active'
    def handler(req):
        nonlocal excluded
        if req.url.path.endswith('/models'):
            excluded = True
        return old_handler(req)
    q.membership = membership
    q.personal_transport = httpx.MockTransport(handler)
    with pytest.raises(JobError, match='forbidden'):
        run(q.submit(generation(profile),principal()))


@pytest.mark.parametrize('actor', [principal('user/bob'), principal('service/agents', service=True)])
def test_other_gm_and_service_cannot_read_personal_finance(personal_queue, actor):
    from rpg_media.api.media import asset_view
    q = personal_queue
    profile = create(q)
    job = run(q.submit(generation(profile),principal()))
    run(q.run_one())
    done = q.get(job.id.removeprefix('job/'),principal())
    asset = q.store.get(done.asset_ids[0].removeprefix('asset/'),actor)
    assert asset is not None
    value = asset_view(asset, principal=actor)
    assert value['cost_amount'] is None and value['cost_status'] == 'private'
    assert Decimal(asset_view(asset, principal=principal())['cost_amount']) == Decimal('0.25')


def test_free_voice_revocation_during_catalogue_blocks_post(personal_queue):
    from pathlib import Path
    from rpg_media.providers.openrouter_speech import OpenRouterSpeechProvider
    from rpg_media.providers.registry import ProviderRegistry, speech_provider_key
    q = personal_queue
    excluded = False
    posts = 0
    audio = Path(__file__).with_name('fixtures').joinpath('silence.mp3').read_bytes()
    async def membership(identity, campaign):
        if campaign and excluded:
            return None
        return identity['campaigns'].get(campaign) if campaign else 'active'
    def handler(req):
        nonlocal excluded, posts
        if req.url.path.endswith('/models'):
            excluded = True
            return httpx.Response(200, json={'data':[{'id':'free/voice','architecture':{'output_modalities':['speech']},'pricing':{'prompt':'0','completion':'0','request':'0'}}]})
        if req.url.path.endswith('/key'):
            return httpx.Response(200, json={'data':{'limit':0}})
        if req.method == 'POST':
            posts += 1
            return httpx.Response(200, content=audio, headers={'content-type':'audio/mpeg','x-generation-id':'gen-free'})
        return httpx.Response(200, json={'data':{'id':'gen-free','model':'free/voice','total_cost':'0'}})
    provider = OpenRouterSpeechProvider(api_key='free-key',model='free/voice',transport=httpx.MockTransport(handler))
    q.providers = ProviderRegistry({speech_provider_key('free/voice'):provider},speech_models=('free/voice',),default_speech_model='free/voice')
    q.membership = membership
    job = run(q.submit(Generation(provider='openrouter-speech',campaign_ref='campaign/alpha',speech={'text':'Texte privé campagne'}),principal()))
    run(q.run_one())
    assert posts == 0


def test_two_model_origins_image_and_voice_via_personal_openrouter(personal_queue):
    import base64
    import io
    import json
    from pathlib import Path
    from PIL import Image
    from rpg_media.core.models import BudgetReservation
    q = personal_queue
    models = {'openai/reviewer-image':'image', 'google/reviewer-image':'image',
              'openai/reviewer-voice':'speech', 'mistralai/reviewer-voice':'speech'}
    picture = io.BytesIO()
    Image.new('RGB',(64,64)).save(picture, format='PNG')
    audio = Path(__file__).with_name('fixtures').joinpath('silence.mp3').read_bytes()
    posts = []
    receipts = {}
    def handler(req):
        assert req.url.host == 'openrouter.ai'
        if req.url.path.endswith('/models'):
            return httpx.Response(200,json={'data':[{'id':model,'architecture':{'output_modalities':[kind]},'pricing':{'prompt':'1','completion':'1','request':'0'}} for model,kind in models.items()]})
        if req.url.path.endswith('/key'):
            return httpx.Response(200,json={'data':{'limit':1,'limit_remaining':1}})
        if req.method == 'POST':
            body = json.loads(req.content)
            model = body['model']
            posts.append(model)
            if models[model] == 'image':
                return httpx.Response(200,json={'data':[{'b64_json':base64.b64encode(picture.getvalue()).decode()}],'usage':{'cost':'0.1'}})
            assert body['input'] == 'Bonjour…\n  texte exact'
            receipt = 'receipt-' + str(len(posts))
            receipts[receipt] = model
            return httpx.Response(200,content=audio,headers={'content-type':'audio/mpeg','x-generation-id':receipt})
        receipt = req.url.params['id']
        return httpx.Response(200,json={'data':{'id':receipt,'model':receipts[receipt],'total_cost':'0.1'}})
    q.personal_transport = httpx.MockTransport(handler)
    actual_models = []
    for model,kind in models.items():
        profile = run(q.save_personal(PersonalInput(kind=kind,model=model,api_key='fictional-private-key',budget_usd='1'),principal()))
        request = Generation(provider='openrouter-' + kind, personal_model_id=profile['id'],campaign_ref='campaign/alpha',
            **({'image':{'type':'portrait','prompt':'Dragon','width':64,'height':64}} if kind=='image' else {'speech':{'text':'Bonjour…\n  texte exact'}}))
        job = run(q.submit(request,principal()))
        run(q.run_one())
        done = q.get(job.id.removeprefix('job/'),principal())
        assert done.status == 'done'
        asset = q.store.get(done.asset_ids[0].removeprefix('asset/'),principal())
        actual_models.append(asset.model)
        with Session(q.store.engine) as session:
            assert session.get(BudgetReservation,job.id).actual_eur_micros == 0
            assert Decimal(session.get(PersonalReservation,job.id).actual_usd) == Decimal('0.1')
    assert posts == list(models) == actual_models


def test_pending_voice_receipt_preserves_reservation_even_observed_cost(personal_queue):
    q = personal_queue
    def handler(req):
        if req.url.path.endswith('/models'):
            return httpx.Response(200,json={'data':[{'id':'paid/pending','architecture':{'output_modalities':['speech']},'pricing':{'prompt':'1','completion':'1','request':'0'}}]})
        if req.url.path.endswith('/key'):
            return httpx.Response(200,json={'data':{'limit':1,'limit_remaining':1}})
        if req.method == 'POST':
            return httpx.Response(200,content=b'pending audio',headers={'content-type':'audio/mpeg','x-generation-id':'gen-pending'})
        return httpx.Response(200,json={'data':{'id':'gen-pending','model':'paid/pending','finish_reason':None,'total_cost':'0.1'}})
    q.personal_transport = httpx.MockTransport(handler)
    profile = run(q.save_personal(PersonalInput(kind='speech',model='paid/pending',api_key='private-key',budget_usd='1'),principal()))
    job = run(q.submit(Generation(provider='openrouter-speech',personal_model_id=profile['id'],campaign_ref='campaign/alpha',speech={'text':'Bonjour'}),principal()))
    run(q.run_one())
    with Session(q.store.engine) as session:
        record = session.get(PersonalReservation,job.id)
        assert record.status == 'reserved'
        assert record.actual_usd is None
        assert Decimal(record.observed_usd or '0') == Decimal('0.1')


@pytest.mark.parametrize('actor', [principal('user/bob'), principal('service/agents', service=True)])
def test_historical_positive_cost_without_payer_marker_is_private(personal_queue, actor):
    import io
    from PIL import Image
    from rpg_media.api.media import asset_view
    q = personal_queue
    picture = io.BytesIO()
    Image.new('RGB',(64,64)).save(picture,format='PNG')
    asset = q.store.create(picture.getvalue(), type='portrait', mime='image/png',
        request_fingerprint='historical-fingerprint', owner_sub='user/alice',
        campaign_ref='campaign/alpha', provider='historical-provider', model='historical/model',
        cost_amount=Decimal('0.25'), cost_currency='USD')
    shared = q.store.get(asset.id.removeprefix('asset/'),actor)
    assert shared is not None
    value = asset_view(shared, principal=actor)
    assert value['cost_amount'] is None and value['cost_status'] == 'private'
    assert Decimal(asset_view(shared, principal=principal())['cost_amount']) == Decimal('0.25')
