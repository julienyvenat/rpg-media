import asyncio
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from fastapi.testclient import TestClient

from rpg_media.api.app import create_app
from rpg_media.core.jobs import JobError
from .test_mcp import tool
from .test_rest import rest, image_request
from .test_storage import headers, settings, png


def generate(client, key):
    response = client.post('/api/v1/images', json=image_request(image={'type':'battlemap','prompt':'Secret cave','width':64,'height':64,'grid':{'columns':2,'rows':2,'cell_size_px':32}}),
        headers=headers(key,scope='media:generate',sub='user/gm',role='gm'))
    assert response.status_code == 202, response.text
    asyncio.run(client.app.state.queue.run_one())
    receipt = client.get(response.headers['location'],headers=headers(key,sub='user/gm',role='gm')).json()
    assert receipt['status'] == 'done'
    return receipt['asset_ids'][0].removeprefix('asset/')


def test_publication_retry_mcp_revoke_and_current_authority(rest,png):
    client,key,_ = rest
    ident = generate(client,key)
    path = '/api/v1/assets/' + ident
    gm = headers(key,scope='media:generate',sub='user/gm',role='gm')
    player = headers(key,sub='user/alice')
    assert client.get(path,headers=player).status_code == 404
    assert client.get(path+'/file',headers=player).status_code == 404
    body = {'operation_id':str(uuid4()),'expected_version':1,'revealed':True}
    for invalid in ({**body,'revealed':1},{**body,'expected_version':True},{**body,'campaign_ref':'campaign/other'}):
        assert client.patch(path+'/visibility',headers=gm,json=invalid).status_code == 422
    assert client.patch(path+'/visibility',headers=player,json=body).status_code == 403
    player_generate=headers(key,scope='media:generate',sub='user/alice')
    assert client.patch(path+'/visibility',headers=player_generate,json=body).status_code == 403
    from .test_storage import metadata
    private=client.app.state.store.create(png,**metadata(campaign_ref=None,owner_sub='user/gm'))
    private_path='/api/v1/assets/'+private.id.removeprefix('asset/')+'/visibility'
    assert client.patch(private_path,headers=gm,json=body).status_code==404
    no_campaign=headers(key,scope='media:generate',sub='user/other',campaign='campaign/other',role='gm')
    assert client.patch(path+'/visibility',headers=no_campaign,json=body).status_code == 404
    first=client.patch(path+'/visibility',headers=gm,json=body)
    assert first.status_code == 200 and first.json()['visibility_version'] == 2
    assert first.headers['cache-control']=='no-store'
    assert client.patch(path+'/visibility',headers=gm,json=body).json()==first.json()
    assert client.patch(path+'/visibility',headers=gm,json={**body,'revealed':False}).status_code==409
    assert client.patch(path+'/visibility',headers=gm,json={**body,'operation_id':str(uuid4())}).status_code==409
    assert client.get(path,headers=player).json()['visibility_version']==2
    original=client.get(path+'/file',headers=player)
    assert original.status_code==200 and original.headers['cache-control']=='no-store'
    assert client.get('/api/v1/assets',headers=player).json()['total']==1
    revoke={'operation_id':str(uuid4()),'expected_version':2,'revealed':False}
    mcp=tool(client,'set_asset_visibility',{'ident':ident,'body':revoke},gm)
    assert not mcp.get('isError') and mcp['structuredContent']['visibility_version']==3
    assert client.get(path,headers=player).status_code==404
    assert client.get(path+'/file',headers={**player,'If-None-Match':original.headers['etag']}).status_code==404
    assert client.get('/api/v1/assets',headers=player).json()['total']==0
    assert tool(client,'get_asset',{'ident':ident},player)['isError']
    async def excluded(*args): return None
    client.app.state.queue.membership=excluded
    assert client.patch(path+'/visibility',headers=gm,json=body).status_code==404
    async def unavailable(*args): raise JobError('hub_unavailable')
    client.app.state.queue.membership=unavailable
    assert client.patch(path+'/visibility',headers=gm,json=body).status_code==503
    assert client.get(path,headers=headers(key,sub='user/gm',role='gm')).status_code==503
    # Asset révoqué : le jeton du joueur ne l'ouvre pas, refus sans demander au hub (YVE-512).
    assert client.get(path,headers=player).status_code==404


def test_concurrency_receipt_and_restart(rest):
    client,key,_=rest
    ident=generate(client,key)
    path='/api/v1/assets/'+ident+'/visibility'
    gm=headers(key,scope='media:generate',sub='user/gm',role='gm')
    bodies=[{'operation_id':str(uuid4()),'expected_version':1,'revealed':True} for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses=list(pool.map(lambda body:client.patch(path,headers=gm,json=body),bodies))
    assert sorted(response.status_code for response in responses)==[200,409]
    index=next(index for index,response in enumerate(responses) if response.status_code==200)
    settings=client.app.state.queue.store.settings
    membership=client.app.state.queue.membership
    with TestClient(create_app(settings,membership=membership,run_worker=False)) as restarted:
        retry=restarted.patch(path,headers=gm,json=bodies[index])
        assert retry.status_code==200 and retry.json()==responses[index].json()


def test_additive_visibility_migration_preserves_asset(settings, png):
    from rpg_media.core.storage import AssetStore
    from .test_storage import metadata, principal
    store=AssetStore(settings)
    asset=store.create(png,**metadata())
    before=asset.model_dump()
    with store.engine.begin() as connection:
        connection.exec_driver_sql('ALTER TABLE asset DROP COLUMN visibility_version')
    store.close()
    reopened=AssetStore(settings)
    restored=reopened.get(asset.id.removeprefix('asset/'),principal(role='gm'))
    assert restored.visibility_version==1
    assert restored.provenance==before['provenance'] and restored.id==before['id']
    assert reopened.blob_path(restored).read_bytes()==png
    reopened.close()
