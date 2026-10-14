import asyncio
import base64
import json

import httpx
import pytest

from rpg_media.api.media import ImageGeneration
from rpg_media.core.jobs import CampaignPolicyPatch, JobError, JobQueue
from rpg_media.providers.images import OpenAIImageProvider, OpenRouterImageProvider, ProviderError
from rpg_media.providers.registry import ProviderRegistry, configured_providers, image_provider_key
from .test_jobs import membership, principal, queue, run
from .test_image_providers import png
from .test_rest import rest
from .test_storage import headers, settings
from .test_mcp import tool


@pytest.fixture
def models(queue):
    calls=[]
    pricing={key:'0' for key in ('prompt','completion','request','image')}
    def reply(request):
        calls.append(request)
        if request.method=='GET':
            return httpx.Response(200,json={'data':[{'id':model,'architecture':{'output_modalities':['image']},
                'pricing':dict(pricing)} for model in ('test/one','test/two')]})
        return httpx.Response(200,json={'choices':[{'message':{'images':[{'image_url':{
            'url':'data:image/png;base64,'+base64.b64encode(png(64)).decode()}}]}}],'usage':{'cost':0}})
    registry=ProviderRegistry(queue.providers,image_models=('test/one','test/two'),default_image_model='test/one')
    for model in registry.image_models:
        registry[image_provider_key(model)]=OpenRouterImageProvider(model=model,api_key='test',transport=httpx.MockTransport(reply))
    queue.providers=registry
    return queue,calls,pricing


def image(campaign='campaign/alpha',**changes):
    return ImageGeneration(image={'type':'portrait','prompt':'Dragon','width':64,'height':64},campaign_ref=campaign,**changes)


def patch(queue,identity=None,**changes):
    return run(queue.patch_policy('campaign/alpha',CampaignPolicyPatch(**changes),identity or principal()))


def test_current_gm_delegation_permissions_and_persistence(models):
    queue,calls,_=models
    assert patch(queue,responsible_sub='user/bob',image_model='test/two')['effective_image_model']=='test/two'
    bob=principal('user/bob',role='player')
    assert patch(queue,bob,image_model='test/one')['effective_image_model']=='test/one'
    for identity,changes in [(principal('user/carol',role='player'),{'image_model':'test/two'}),
                             (bob,{'responsible_sub':'user/carol'}),
                             (principal(service=True),{'image_model':'test/two'}),
                             (principal(campaign='campaign/beta'),{'image_model':'test/two'})]:
        with pytest.raises(JobError,match='forbidden'):
            patch(queue,identity,**changes)
    reopened=JobQueue(queue.store,queue.providers,membership=membership)
    assert run(reopened.get_policy('campaign/alpha',bob))['responsible_sub']=='user/bob'
    assert patch(queue,image_model=None,responsible_sub=None)['effective_image_model']=='test/one'


def test_delegation_target_must_be_current_player_and_hub_fail_closed(models):
    queue,_,_=models
    async def current(identity,campaign):
        if identity['sub']=='user/bob':
            return None
        return identity['campaigns'].get(campaign)
    queue.membership=current
    with pytest.raises(JobError,match='forbidden'):
        patch(queue,responsible_sub='user/bob')
    patch(queue,responsible_sub='user/carol')
    queue.membership=lambda *args: None  # unexpected hub implementation also fails closed
    with pytest.raises(JobError,match='hub_unavailable'):
        run(queue.get_policy('campaign/alpha',principal()))
    async def excluded(*args):
        return None
    queue.membership=excluded
    for operation in (queue.get_policy('campaign/alpha',principal()),
                      queue.patch_policy('campaign/alpha',CampaignPolicyPatch(),principal()),
                      queue.submit(image(),principal())):
        with pytest.raises(JobError,match='forbidden'):
            run(operation)


def test_policy_model_validation_and_paid_catalogue_never_posts(models):
    queue,calls,pricing=models
    with pytest.raises(JobError,match='model_not_approved'):
        patch(queue,image_model='arbitrary/image:free')
    pricing['request']='0.01'
    with pytest.raises(ProviderError,match='cost_not_free'):
        patch(queue,image_model='test/two')
    assert queue.image_policy('campaign/alpha') is None
    job=run(queue.submit(image(),principal()))
    run(queue.run_one())
    failed=queue.get(job.id.removeprefix('job/'),principal())
    assert failed.status=='failed' and failed.error_code=='cost_not_free'
    assert all(req.method=='GET' for req in calls)


def test_default_model_snapshot_cache_scope_and_no_submission_network(models):
    queue,calls,_=models
    first=run(queue.submit(image(),principal()))
    assert not calls and first.request['model']=='test/one'
    assert run(queue.submit(image(),principal())).id==first.id
    patch(queue,image_model='test/two')
    second=run(queue.submit(image(),principal()))
    assert second.id!=first.id and second.request['model']=='test/two'
    unscoped=run(queue.submit(image(None),principal(campaign=None)))
    other=run(queue.submit(image('campaign/beta'),principal(campaign='campaign/beta')))
    assert unscoped.request['model']==other.request['model']=='test/one'
    assert len({first.id,second.id,unscoped.id,other.id})==4
    run(queue.run_one())
    run(queue.run_one())
    posted=[json.loads(req.content)['model'] for req in calls if req.method=='POST']
    assert posted==['test/one','test/two']
    assert queue.get(first.id.removeprefix('job/'),principal()).status=='done'


def test_override_and_removed_allowlist_do_not_bypass_policy(models):
    queue,calls,_=models
    queue.providers["openai-image"]=OpenAIImageProvider(model="test/paid",api_key="test")
    for changes in ({'model':'test/unapproved:free'}, {'provider':image_provider_key('test/one')},
                    {'provider':'fake','model':'test/two'}, {'provider':'openai-image'}):
        with pytest.raises(JobError,match='model_not_approved'):
            run(queue.submit(image(**changes),principal()))
    job=run(queue.submit(image(model='test/two'),principal()))
    queue.providers.image_models=('test/one',)
    run(queue.run_one())
    assert queue.get(job.id.removeprefix('job/'),principal()).error_code=='model_not_approved'
    assert not calls


def test_empty_operator_list_rejects_real_even_suffix_free(monkeypatch,queue):
    monkeypatch.setenv('OPENROUTER_API_KEY','test')
    monkeypatch.delenv('MEDIA_OPENROUTER_IMAGE_MODEL',raising=False)
    monkeypatch.delenv('MEDIA_OPENROUTER_FREE_IMAGE_MODELS',raising=False)
    queue.providers=configured_providers()
    with pytest.raises(JobError,match='provider_unavailable'):
        run(queue.submit(image(),principal()))
    with pytest.raises(JobError,match='model_not_approved'):
        run(queue.submit(image(model='test/image:free'),principal()))
    monkeypatch.setenv('MEDIA_OPENROUTER_IMAGE_MODEL','test/image:free')
    with pytest.raises(ValueError,match='operator approved'):
        configured_providers()


def test_policy_rest_mcp_shared_core_and_scopes(rest,models):
    client,key,_=rest
    source,_,_=models
    client.app.state.queue.providers=source.providers
    gm=headers(key,role='gm',scope='media:generate')
    body={'responsible_sub':'user/bob','image_model':'test/two'}
    response=client.patch('/api/v1/campaigns/alpha/media-policy',json=body,headers=gm)
    result=tool(client,'update_campaign_media_policy',{'campaign_ref':'campaign/alpha','body':body},gm)
    assert response.status_code==200 and result['structuredContent']==response.json()
    read=headers(key,scope='media:read',role='gm')
    assert tool(client,'get_campaign_media_policy',{'campaign_ref':'campaign/alpha'},read)['structuredContent']==client.get('/api/v1/campaigns/alpha/media-policy',headers=read).json()
    assert client.patch('/api/v1/campaigns/alpha/media-policy',json={},headers=read).status_code==403
    bob=headers(key,sub='user/bob',scope='media:generate')
    assert client.patch('/api/v1/campaigns/alpha/media-policy',json={'image_model':'test/one'},headers=bob).status_code==200
    denied=tool(client,'update_campaign_media_policy',{'campaign_ref':'campaign/alpha','body':{'responsible_sub':None}},bob)
    assert denied['isError'] and denied['structuredContent']['error']['code']=='forbidden'
    outsider=headers(key,campaign='campaign/beta')
    assert client.get('/api/v1/campaigns/alpha/media-policy',headers=outsider).status_code==403


def test_delegation_revoked_during_catalogue_wait_cannot_write(models):
    queue,_,_=models
    patch(queue,responsible_sub='user/bob')
    async def race():
        reached=asyncio.Event()
        release=asyncio.Event()
        provider=queue.providers[image_provider_key('test/two')]
        async def delayed():
            reached.set()
            await release.wait()
            return ['image']
        provider.validate_free_model=delayed
        pending=asyncio.create_task(queue.patch_policy('campaign/alpha',
            CampaignPolicyPatch(image_model='test/two'),principal('user/bob',role='player')))
        await reached.wait()
        await queue.patch_policy('campaign/alpha',CampaignPolicyPatch(responsible_sub=None),principal())
        release.set()
        with pytest.raises(JobError,match='forbidden'):
            await pending
    run(race())
    assert queue.policy_view('campaign/alpha')['image_model'] is None


@pytest.mark.parametrize('removed', ['gm', 'delegate', 'target', 'hub'])
def test_membership_changed_during_catalogue_wait_cannot_write(models,removed):
    queue,_,_=models
    if removed=='delegate':
        patch(queue,responsible_sub='user/bob')
    before=queue.policy_view('campaign/alpha')
    actor=principal('user/bob',role='player') if removed=='delegate' else principal()
    body=CampaignPolicyPatch(image_model='test/two',responsible_sub='user/carol') if removed=='target' else CampaignPolicyPatch(image_model='test/two')
    async def race():
        reached=asyncio.Event()
        release=asyncio.Event()
        changed=False
        checked=[]
        async def current(identity,campaign):
            checked.append((identity['sub'],changed))
            if changed:
                if removed=='hub':
                    raise OSError('PRIVATE upstream failure')
                excluded='user/carol' if removed=='target' else actor['sub']
                if identity['sub']==excluded:
                    return None
            return identity['campaigns'].get(campaign)
        queue.membership=current
        async def delayed():
            reached.set()
            await release.wait()
            return ['image']
        queue.providers[image_provider_key('test/two')].validate_free_model=delayed
        pending=asyncio.create_task(queue.patch_policy('campaign/alpha',body,actor))
        await reached.wait()
        changed=True
        release.set()
        with pytest.raises(JobError,match='hub_unavailable' if removed=='hub' else 'forbidden'):
            await pending
        expected_subject='user/carol' if removed=='target' else actor['sub']
        assert (expected_subject,True) in checked
    run(race())
    assert queue.policy_view('campaign/alpha')==before
