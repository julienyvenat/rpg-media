"""Disposable real hub authority and HTTP server for media publication tests."""
import json
from pathlib import Path
import socket
import sys
import threading
import time

import uvicorn
from rpg_hub.api.app import create_app
from rpg_hub.config import Settings


data = Path(sys.argv[1])
with socket.socket() as sock:
    sock.bind(('127.0.0.1',0))
    port = sock.getsockname()[1]
origin='http://127.0.0.1:'+str(port)
app=create_app(Settings(data,'sqlite:///'+str(data/'hub.sqlite'),origin=origin,development=True))
accounts,issuer,campaigns=app.state.accounts,app.state.issuer,app.state.campaigns
password='A-real-long-test-password'
gm=accounts.bootstrap('admin',password)
alice=accounts.register('alice',password,accounts.invite(gm.id))
issuer.rotate()
cookies={name:accounts.login(name,password,'harness')[1] for name in ('admin','alice')}
actor={'sub':gm.id,'token_use':'user','scope':['hub:read','hub:write'],'campaigns':{}}
campaign=campaigns.create(actor,{'en':'Publish real map'},'codex:universe/aria','dnd5e-srd-5.2.1','ai')
other=campaigns.create(actor,{'en':'Other campaign'},'codex:universe/other','dnd5e-srd-5.2.1','ai')
campaigns.accept({**actor,'sub':alice.id},campaigns.invite(actor,campaign.id))
secret=issuer.register_service(gm.id,cookies['admin'],'media',{'rpg-hub':['hub:membership']},
    {campaign.id:'gm',other.id:'gm'},True)
machine_secret=issuer.register_service(gm.id,cookies['admin'],'table',{'rpg-media':['media:read','media:generate']},
    {campaign.id:'gm'},False)
characters_secret=issuer.register_service(gm.id,cookies['admin'],'characters',
    {'rpg-media':['media:read','media:generate'],'rpg-hub':['hub:membership']}, {campaign.id:'gm'},True)
characters_hub=data/'characters-hub.token'
characters_hub.touch(mode=0o600)
characters_hub.write_text(issuer.service_token('characters',characters_secret,'rpg-hub',['hub:membership'])['access_token'])
token=issuer.service_token('media',secret,'rpg-hub',['hub:membership'])['access_token']
path=data/'membership.token'
path.touch(mode=0o600)
path.write_text(token)
server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='error'))
threading.Thread(target=server.run,daemon=True).start()
while not server.started:
    time.sleep(.02)
result={'origin':origin,'campaign':campaign.id,'other':other.id,'token_file':str(path)}
result['tokens']={name:issuer.user_token(cookie,'rpg-media')['access_token'] for name,cookie in cookies.items()}
result['tokens']['table']=issuer.service_token('table',machine_secret,'rpg-media',['media:read','media:generate'])['access_token']
result['characters_hub_token_file']=str(characters_hub)
result['tokens']['characters']=issuer.service_token('characters',characters_secret,'rpg-media',['media:read','media:generate'])['access_token']
result['character_tokens']={name:issuer.user_token(cookie,'rpg-characters')['access_token'] for name,cookie in cookies.items()}
print(json.dumps(result),flush=True)
for line in sys.stdin:
    command=json.loads(line)
    if command['op']=='exclude':
        campaigns.remove(actor,campaign.id,alice.id)
    elif command['op']=='revoke_table':
        issuer.revoke_service(gm.id,cookies['admin'],'table')
    elif command['op']=='revoke_characters':
        issuer.revoke_service(gm.id,cookies['admin'],'characters')
    elif command['op']=='unallocate_characters':
        from sqlmodel import Session
        from rpg_hub.identity.issuer import ServiceClient
        with Session(accounts.engine) as session:
            target=session.get(ServiceClient,'characters')
            target.campaigns={}
            session.add(target);session.commit()
    elif command['op']=='stop_http':
        server.should_exit=True
        while server.started and not server.should_exit:
            time.sleep(.02)
    print(json.dumps({'ok':True}),flush=True)
