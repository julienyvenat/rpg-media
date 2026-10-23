"""Real hub issuer/JWKS/live membership → actual media job → publication/revocation."""
import asyncio
import jwt
from dataclasses import replace
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

from rpg_media.api.app import create_app
from rpg_media.core.membership import HubMembership
from .test_storage import settings


@pytest.fixture
def real_hub(tmp_path):
    root=Path(__file__).resolve().parents[2]
    runtime=Path(os.environ.get('MEDIA_TEST_HUB_PYTHON',sys.executable))
    assert runtime.exists(), 'Real hub runtime required; set MEDIA_TEST_HUB_PYTHON'
    folder=tmp_path/'hub'
    # rpg-kit refuses a token file whose directory is group/other writable (umask 002).
    folder.mkdir(mode=0o700)
    env=dict(os.environ,PYTHONPATH=str(root/'rpg-hub'))
    with (tmp_path/'hub.log').open('w') as log:
        proc=subprocess.Popen([str(runtime),str(Path(__file__).parent/'support/visibility_hub.py'),str(folder)],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=log,text=True,env=env)
        try:
            selector=selectors.DefaultSelector()
            selector.register(proc.stdout,selectors.EVENT_READ)
            assert selector.select(timeout=30), 'Real hub startup timed out'
            line=proc.stdout.readline()
            assert line, (tmp_path/'hub.log').read_text()[-1500:]
            data=json.loads(line)
            def command(op):
                proc.stdin.write(json.dumps({'op':op})+'\n');proc.stdin.flush()
                assert selector.select(timeout=10)
                assert json.loads(proc.stdout.readline())=={'ok':True}
            yield proc,data,command
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def test_real_job_publish_revoke_exclusion_machine_and_outage(real_hub,settings,tmp_path):
    proc,hub,command=real_hub
    jwks=tmp_path/'public-jwks.json'
    jwks.write_text(httpx.get(hub['origin']+'/.well-known/jwks.json',trust_env=False).text)
    configured=replace(settings,development=True,issuer=hub['origin'],jwks_file=jwks)
    membership=HubMembership(hub['origin'],hub['token_file'],development=True)
    auth={name:{'Authorization':'Bearer '+token} for name,token in hub['tokens'].items()}
    with TestClient(create_app(configured,membership=membership,run_worker=False)) as client:
        def generate(campaign):
            body={'provider':'fake-image','campaign_ref':campaign,'universe_ref':'codex:universe/aria',
                'image':{'type':'battlemap','prompt':'UNPUBLISHED_REAL_MAP','width':64,'height':64,
                         'grid':{'columns':2,'rows':2,'cell_size_px':32}}}
            response=client.post('/api/v1/images',headers=auth['admin'],json=body)
            assert response.status_code==202,response.text
            asyncio.run(client.app.state.queue.run_one())
            job=client.get(response.headers['location'],headers=auth['admin']).json()
            assert job['status']=='done',job
            return '/api/v1/assets/'+job['asset_ids'][0].removeprefix('asset/')
        path=generate(hub['campaign'])
        other=generate(hub['other'])
        before=client.get(path,headers=auth['admin']).json()
        original=client.get(path+'/file',headers=auth['admin']).content
        assert original.startswith(b'\x89PNG')
        assert before['revealed'] is False and before['visibility_version']==1
        assert client.get(path,headers=auth['alice']).status_code==404
        assert client.get(path+'/file',headers=auth['alice']).status_code==404
        body={'revealed':True,'operation_id':str(uuid4()),'expected_version':1}
        assert client.patch(other+'/visibility',headers=auth['table'],json=body).status_code==403
        assert client.patch(path+'/visibility',headers=auth['table'],json=body).status_code==403
        owner=jwt.decode(hub['tokens']['admin'],options={'verify_signature':False})['sub']
        shared=body|{'owner_sub':owner,'campaign_ref':hub['campaign']}
        presentation='/api/v1/presentation-assets/'+path.split('/')[-1]+'/visibility'
        foreign='/api/v1/presentation-assets/'+other.split('/')[-1]+'/visibility'
        assert client.patch(foreign,headers=auth['table'],json=shared).status_code==404
        response=client.patch(presentation,headers=auth['table'],json=shared)
        assert response.status_code==200,response.text
        assert client.patch(presentation,headers=auth['table'],json=shared).json()==response.json()
        assert client.get(path+'/file',headers=auth['alice']).content==original
        after=client.get(path,headers=auth['alice']).json()
        assert after['provenance']==before['provenance'] and after['content_sha256']==before['content_sha256']
        page=client.get('/api/v1/assets?limit=1',headers=auth['alice']).json()
        assert page['total']==1 and len(page['items'])==1
        revoke={'revealed':False,'operation_id':str(uuid4()),'expected_version':2}
        assert client.patch(path+'/visibility',headers=auth['admin'],json=revoke).status_code==200
        assert client.get(path,headers=auth['alice']).status_code==404
        assert client.get(path+'/file',headers=auth['alice']).status_code==404
        assert client.patch(path+'/visibility',headers=auth['admin'],json={**body,'operation_id':str(uuid4()),'expected_version':3}).status_code==200
        command('exclude')
        # The old still-valid JWT cannot retain campaign access after removal.
        assert client.get(path,headers=auth['alice']).status_code==404
        assert client.get(path+'/file',headers=auth['alice']).status_code==404
        assert client.get('/api/v1/assets',headers=auth['alice']).json()['total']==0
        command('revoke_table')
        assert client.patch(presentation,headers=auth['table'],json=shared).status_code==403
        proc.terminate();proc.wait(timeout=10)
        assert client.get(path,headers=auth['admin']).status_code==503
        assert client.patch(path+'/visibility',headers=auth['admin'],json=body).status_code==503


def test_real_hub_active_check_without_campaign(real_hub):
    """Unscoped account check against the real hub (campaign_ref '' in its answer)."""
    proc,hub,command=real_hub
    import jwt
    membership=HubMembership(hub['origin'],hub['token_file'],development=True)
    alice=jwt.decode(hub['tokens']['alice'],options={'verify_signature':False})['sub']
    assert asyncio.run(membership({'sub':alice},None))=='active'
    assert asyncio.run(membership({'sub':alice},hub['campaign']))=='player'
    command('exclude')
    assert asyncio.run(membership({'sub':alice},hub['campaign'])) is None
    assert asyncio.run(membership({'sub':alice},None))=='active'
