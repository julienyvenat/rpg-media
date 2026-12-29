import asyncio
import json
import os
import sys
from uuid import UUID, uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from rpg_media.mcp.server import create_mcp
from .test_rest import rest, image_request
from .test_storage import headers, png, settings


def tool(client,name,arguments=None,auth=None):
    response=client.post('/mcp',headers={'Host':'localhost','Accept':'application/json, text/event-stream',**(auth or {})},
        json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':arguments or {}}})
    assert response.status_code==200,response.text
    return response.json()['result']


def test_mcp_http_generation_and_views_equal_rest(rest):
    client,key,_=rest
    generated=tool(client,'generate_image',{'body':image_request()},headers(key,scope='media:generate'))
    assert not generated.get('isError',False),generated
    job=generated['structuredContent']
    same=client.post('/api/v1/images',json=image_request(),headers=headers(key,scope='media:generate'))
    assert same.json()==job
    ident=job['id'].removeprefix('job/')
    asyncio.run(client.app.state.queue.run_one())
    read=headers(key,sub='user/gm',role='gm')
    mcpjob=tool(client,'get_job',{'ident':ident},read)
    assert not mcpjob.get('isError',False),mcpjob
    assert mcpjob['structuredContent']==client.get('/api/v1/jobs/'+ident,headers=read).json()
    asset=mcpjob['structuredContent']['asset_ids'][0].removeprefix('asset/')
    assert tool(client,'get_asset',{'ident':asset,'lang':'fr'},read)['structuredContent']==client.get('/api/v1/assets/'+asset+'?lang=fr',headers=read).json()
    assert tool(client,'list_styles',{'lang':'fr','limit':1},read)['structuredContent']==client.get('/api/v1/styles?lang=fr&limit=1',headers=read).json()
    speech={'speech':{'text':'Bonjour. '*1000,'format':'wav','lang':'fr'},'campaign_ref':'campaign/alpha','provider':'fake-speech'}
    vocal=tool(client,'generate_speech',{'body':speech},headers(key,scope='media:generate'))['structuredContent']
    asyncio.run(client.app.state.queue.run_one())
    ident=vocal['id'].removeprefix('job/')
    assert tool(client,'get_job',{'ident':ident},read)['structuredContent']==client.get('/api/v1/jobs/'+ident,headers=read).json()


def test_mcp_scopes_isolation_errors_and_http_correlation(rest):
    client,key,_=rest
    request_id=str(uuid4())
    result=tool(client,'list_styles',auth={'X-Request-ID':request_id})
    assert result['isError'] and result['structuredContent']['error']['code']=='unauthorized'
    assert result['structuredContent']['request_id']==request_id
    wrong=tool(client,'generate_image',{'body':image_request()},headers(key))
    assert wrong['isError'] and wrong['structuredContent']['error']['code']=='forbidden'
    generated=tool(client,'generate_image',{'body':image_request()},headers(key,scope='media:generate'))['structuredContent']
    ident=generated['id'].removeprefix('job/')
    outsider=tool(client,'get_job',{'ident':ident},headers(key,sub='user/bob'))
    assert outsider['isError'] and outsider['structuredContent']['error']['code']=='not_found'
    async def excluded(*args):
        return None
    client.app.state.queue.membership=excluded
    denied=tool(client,'generate_image',{'body':image_request()},headers(key,scope='media:generate'))
    assert denied['isError'] and denied['structuredContent']['error']['code']=='forbidden'


def test_invalid_mcp_body_never_echoes_private_prompt(rest):
    client,key,_=rest
    body=image_request()
    body['image']['width']=1
    request_id=str(uuid4())
    result=tool(client,'generate_image',{'body':body},{**headers(key,scope='media:generate'),'X-Request-ID':request_id})
    assert result['isError']
    assert 'PRIVATE_STORY' not in json.dumps(result)
    assert result['structuredContent']['error']['code']=='validation_error'
    assert result['structuredContent']['request_id']==request_id


def test_stdio_token_reloaded_and_fifo_refused_each_call(rest,tmp_path,monkeypatch):
    client,key,_=rest
    path=tmp_path/'access.token'
    bearer=headers(key)['Authorization'].removeprefix('Bearer ')
    path.write_text(bearer)
    path.chmod(0o600)
    monkeypatch.setenv('RPG_TOKEN_FILE',str(path))
    server=create_mcp(client.app.state.queue,client.app.state.store,client.app.state.identity,transport='stdio')
    assert not asyncio.run(server.call_tool('list_styles',{})).is_error
    path.write_text('SECRET_SENTINEL')
    result=asyncio.run(server.call_tool('list_styles',{}))
    assert result.is_error and result.structured_content['error']['code']=='unauthorized'
    assert 'SECRET_SENTINEL' not in json.dumps(result.structured_content)
    path.unlink()
    os.mkfifo(path,0o600)
    assert asyncio.run(server.call_tool('list_styles',{})).is_error


def test_stdio_real_protocol_and_safe_unique_invocation_logs(tmp_path):
    async def check():
        env={**os.environ,'MEDIA_DATA_DIR':str(tmp_path/'data')}
        env.pop('RPG_TOKEN_FILE',None)
        env.pop('MEDIA_DATABASE_URL',None)
        env.pop('MEDIA_HUB_TOKEN_FILE',None)
        env.pop('MEDIA_JWKS_FILE',None)
        params=StdioServerParameters(command=sys.executable,args=['-m','rpg_media.cli','mcp'],env=env)
        with (tmp_path/'events.log').open('w') as errlog:
            async with stdio_client(params,errlog=errlog) as (reader,writer):
                async with ClientSession(reader,writer) as session:
                    await session.initialize()
                    tools=await session.list_tools()
                    assert {t.name for t in tools.tools}=={'set_asset_visibility','service_info','generate_image','generate_speech','generate_sound','generate_music','get_job','cancel_job','get_asset','list_styles','get_campaign_media_policy','update_campaign_media_policy','list_personal_models','create_personal_model','update_personal_model','delete_personal_model','get_session_transcript'}
                    assert not (await session.call_tool('service_info',{})).is_error
                    failed=await session.call_tool('list_styles',{})
                    assert failed.is_error and failed.structured_content['error']['code']=='unauthorized'
                    assert not (await session.call_tool('service_info',{})).is_error
    asyncio.run(asyncio.wait_for(check(),timeout=30))
    records=[json.loads(line) for line in (tmp_path/'events.log').read_text().splitlines() if line.startswith('{')]
    events=[record for record in records if record['event']=='mcp_tool']
    ids=[str(UUID(event['request_id'])) for event in events]
    assert len(ids)==3 and len(set(ids))==3
    assert all(event['service']=='rpg-media' for event in events)


@pytest.mark.parametrize('kind', ['image', 'speech'])
def test_default_provider_unconfigured_refused_equally_rest_mcp(rest, monkeypatch, kind):
    from rpg_media.providers.registry import configured_providers

    client,key,_=rest
    for variable in ('OPENROUTER_API_KEY','OPENAI_API_KEY','GEMINI_API_KEY'):
        monkeypatch.delenv(variable,raising=False)
    client.app.state.queue.providers=configured_providers()
    body=({'image':{'type':'portrait','prompt':'A dragon','width':1024,'height':1024}}
          if kind=='image' else {'speech':{'text':'Bonjour.'}})
    body['campaign_ref']='campaign/alpha'
    route='images' if kind=='image' else 'speech'
    auth=headers(key,scope='media:generate')
    response=client.post('/api/v1/'+route,json=body,headers=auth)
    result=tool(client,'generate_'+kind,{'body':body},auth)
    assert response.status_code==503
    assert result['isError']
    assert response.json()['error']==result['structuredContent']['error']
    assert response.json()['error']['details']==[{'code':'provider_unavailable'}]


def test_configured_default_openrouter_job_shared_rest_mcp(rest, monkeypatch):
    import base64
    import httpx
    from rpg_media.providers.registry import configured_providers
    from .test_image_providers import png as image_png

    client,key,_=rest
    monkeypatch.setenv('OPENROUTER_API_KEY','TEST_KEY')
    monkeypatch.setenv('MEDIA_OPENROUTER_IMAGE_MODEL','test/image:free')
    monkeypatch.setenv('MEDIA_OPENROUTER_FREE_IMAGE_MODELS','test/image:free')
    providers=configured_providers()
    calls=[]
    encoded=base64.b64encode(image_png(1024)).decode()
    def reply(request):
        calls.append(request)
        if request.method=='GET':
            return httpx.Response(200,json={'data':[{'id':'test/image:free',
                'architecture':{'output_modalities':['image']},
                'pricing':{'prompt':'0','completion':'0','request':'0','image':'0'}}]})
        return httpx.Response(200,json={'choices':[{'message':{'images':[
            {'image_url':{'url':'data:image/png;base64,'+encoded}}]}}],'usage':{'cost':0}})
    providers['openrouter-image:test/image:free'].transport=httpx.MockTransport(reply)
    client.app.state.queue.providers=providers
    body={'image':{'type':'portrait','prompt':'A dragon','width':1024,'height':1024},
          'campaign_ref':'campaign/alpha'}
    auth=headers(key,scope='media:generate')
    response=client.post('/api/v1/images',json=body,headers=auth)
    result=tool(client,'generate_image',{'body':body},auth)
    assert response.status_code==202 and not result.get('isError',False)
    assert response.json()==result['structuredContent']
    assert response.json()['provider']=='openrouter'
    asyncio.run(client.app.state.queue.run_one())
    done=client.get(response.headers['location'],headers=headers(key)).json()
    assert done['status']=='done' and done['provider']=='openrouter'
    assert [request.method for request in calls]==['GET','POST']


def test_configured_default_openai_mp3_refused_for_unknown_cost_rest_mcp(rest, monkeypatch):
    import httpx
    from rpg_media.providers.registry import configured_providers

    client,key,_=rest
    monkeypatch.setenv('OPENAI_API_KEY','TEST_KEY')
    monkeypatch.setenv('MEDIA_OPENAI_SPEECH_MODEL','tts-1')
    providers=configured_providers()
    def forbidden(request):
        pytest.fail('Unknown billing must refuse before HTTP')
    assert 'openai-speech' not in providers
    client.app.state.queue.providers=providers
    body={'speech':{'text':'Bonjour.'},'campaign_ref':'campaign/alpha'}
    auth=headers(key,scope='media:generate')
    response=client.post('/api/v1/speech',json=body,headers=auth)
    result=tool(client,'generate_speech',{'body':body},auth)
    assert response.status_code==503 and result['isError']
    assert response.json()['error']==result['structuredContent']['error']
    assert response.json()['error']['details']==[{'code':'provider_unavailable'}]


def test_explicit_fake_speech_mp3_refused_equally_rest_mcp(rest):
    client,key,_=rest
    body={'speech':{'text':'Bonjour.'},'provider':'fake-speech','campaign_ref':'campaign/alpha'}
    auth=headers(key,scope='media:generate')
    response=client.post('/api/v1/speech',json=body,headers=auth)
    result=tool(client,'generate_speech',{'body':body},auth)
    assert response.status_code==422 and result['isError']
    assert response.json()['error']==result['structuredContent']['error']
    assert response.json()['error']['details']==[{'code':'unsupported_format'}]


def test_mcp_cancel_job_equals_rest(rest):
    from .test_preparation import service
    client,key,_=rest
    machine=service(key)
    body={'image':{'type':'portrait','prompt':'Ambush','width':64,'height':64},'provider':'fake-image',
          'universe_ref':'codex:universe/coast','priority':'anticipated'}
    job=tool(client,'generate_image',{'body':body},machine)['structuredContent']
    assert job['priority']=='anticipated'
    ident=job['id'].removeprefix('job/')
    cancelled=tool(client,'cancel_job',{'ident':ident},machine)
    assert not cancelled.get('isError',False),cancelled
    assert cancelled['structuredContent']==client.get('/api/v1/jobs/'+ident,headers=machine).json()
    assert cancelled['structuredContent']['error_code']=='cancelled'
    assert tool(client,'cancel_job',{'ident':str(uuid4())},machine)['isError']
