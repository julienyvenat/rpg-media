import io,wave
from uuid import uuid4
import pytest
from sqlmodel import Session,select
from tests.test_rest import rest,image_request
from tests.test_storage import settings,headers,png
from rpg_media.core.models import Asset,Job

@pytest.fixture
def uploads(rest):
 client,key,_=rest
 members={('service/table','campaign/alpha'):'gm',('user/alice','campaign/alpha'):'gm'}
 async def membership(actor,campaign):return members.get((actor['sub'],campaign))
 client.app.state.queue.membership=membership
 output=io.BytesIO()
 with wave.open(output,'wb') as audio:
  audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(8000);audio.writeframes(b'\0\0'*800)
 return client,key,members,output.getvalue()

def auth(key,**over):
 return headers(key,**dict({'scope':'media:generate','sub':'service/table','token_use':'service','roles':['service'],'role':'gm'},**over))
def send(world,params=None,authorization=None,content=None,mime='audio/wav'):
 client,key,_,raw=world
 query={'operation_id':str(uuid4()),'owner_sub':'user/alice','campaign_ref':'campaign/alpha','universe_ref':'codex:universe/alpha','kind':'music','title':'My private music',**(params or {})}
 return client.post('/api/v1/presentation-assets',params=query,headers=(auth(key) if authorization is None else authorization)|{'Content-Type':mime},content=raw if content is None else content)

def test_valid_import_private_idempotent_and_no_fake_job(uploads):
 client,_,_,_=uploads
 operation=str(uuid4())
 response=send(uploads,{'operation_id':operation})
 assert response.status_code==201,response.text
 assert send(uploads,{'operation_id':operation}).json()==response.json()
 assert send(uploads,{'operation_id':operation,'title':'Other'}).status_code==409
 with Session(client.app.state.store.engine) as db:
  assets=db.exec(select(Asset)).all()
  assert len(assets)==1 and assets[0].type=='music' and assets[0].revealed is False and assets[0].provider=='upload'
  assert db.exec(select(Job)).all()==[]

@pytest.mark.parametrize('case',['service','owner','allocation'])
def test_narrow_authority_and_current_gm_owner(uploads,case):
 client,key,members,_=uploads
 if case=='owner':members[('user/alice','campaign/alpha')]='player'
 if case=='allocation':members[('service/table','campaign/alpha')]=None
 response=send(uploads,authorization=auth(key,sub='service/characters') if case=='service' else None)
 assert response.status_code==403
 with Session(client.app.state.store.engine) as db:assert not db.exec(select(Asset)).all()


def test_revoke_during_validation_stops_commit(uploads,monkeypatch):
 import rpg_media.api.imports as module
 client,_,members,_=uploads
 original=module.normalized
 def changed(*args):
  result=original(*args);members[('user/alice','campaign/alpha')]=None;return result
 monkeypatch.setattr(module,'normalized',changed)
 assert send(uploads).status_code==403
 with Session(client.app.state.store.engine) as db:assert not db.exec(select(Asset)).all()

@pytest.mark.parametrize('content,mime,kind',[(b'<svg/>','image/svg+xml','scene'),(b'not-mp3','audio/mpeg','music'),(b'RIFFbad','audio/wav','voice'),(b'not png','image/png','scene')])
def test_invalid_formats_are_controlled(uploads,content,mime,kind):
 assert send(uploads,{'kind':kind},content=content,mime=mime).status_code==422


def test_service_table_cannot_use_generic_paid_generation_route(uploads):
 client,key,_,_=uploads
 response=client.post('/api/v1/images',headers=auth(key),json=image_request())
 assert response.status_code==403

def reveal(world,asset,**patch):
 client,key,_,_=world
 return client.patch('/api/v1/presentation-assets/'+asset.split('/')[-1]+'/visibility',headers=auth(key),json={'operation_id':str(uuid4()),'expected_version':1,'revealed':True,'owner_sub':'user/alice','campaign_ref':'campaign/alpha',**patch})

def test_dedicated_reveal_checks_live_owner_and_receipt(uploads):
 client,_,members,_=uploads
 ref=send(uploads).json()['asset_ref']
 operation=str(uuid4())
 first=reveal(uploads,ref,operation_id=operation)
 assert first.status_code==200
 assert reveal(uploads,ref,operation_id=operation).json()==first.json()
 members[('user/alice','campaign/alpha')]='player'
 assert reveal(uploads,ref,operation_id=operation).status_code==403


def test_service_revoked_during_last_owner_check_cannot_publish(uploads):
 client,_,members,_=uploads
 ref=send(uploads).json()['asset_ref']
 owner_checks={'n':0}
 async def membership(actor,campaign):
  if actor['sub']=='user/alice':
   owner_checks['n']+=1
   if owner_checks['n']==2:members[('service/table','campaign/alpha')]=None
  return members.get((actor['sub'],campaign))
 client.app.state.queue.membership=membership
 assert reveal(uploads,ref).status_code==403
 with Session(client.app.state.store.engine) as db:assert db.get(Asset,ref.removeprefix('media:')).revealed is False


def test_raw_upload_limit_preserves_error_headers(uploads):
 client,_,_,_=uploads
 response=send(uploads,content=b'x'*(8*1024*1024+1))
 assert response.status_code==413
 assert response.headers['cache-control']=='no-store'
 assert response.headers.get('x-request-id')
 with Session(client.app.state.store.engine) as db:assert not db.exec(select(Asset)).all()


def test_oversized_dimensions_rejected_before_storage(uploads):
 from PIL import Image
 client,_,_,_=uploads
 buffer=io.BytesIO();Image.new('RGB',(9000,1)).save(buffer,format='PNG')
 response=send(uploads,{'kind':'scene'},content=buffer.getvalue(),mime='image/png')
 assert response.status_code==422
 with Session(client.app.state.store.engine) as db:assert not db.exec(select(Asset)).all()
