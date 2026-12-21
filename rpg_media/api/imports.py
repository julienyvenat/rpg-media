"""Private, quota-bound scene/audio imports from the authenticated Table service."""
import asyncio
from decimal import Decimal
import hashlib
import io
import json
import math
from time import time
from typing import Literal
from uuid import UUID,uuid5,NAMESPACE_URL
import warnings
import wave

from fastapi import Depends,HTTPException,Query,Request
from PIL import Image,ImageOps
from mutagen.mp3 import MP3
from sqlmodel import Session,select
from sqlalchemy import func
from starlette.concurrency import run_in_threadpool
from rpg_media.core.auth import authenticated_principal, generate_principal
from rpg_media.core.jobs import JobError, preparing
from rpg_media.core.models import Asset
from rpg_media.providers.images import ProviderError

MAX_BYTES=8*1024*1024


def normalized(raw,mime):
    if mime in ('image/png','image/jpeg'):
        with warnings.catch_warnings():
            warnings.simplefilter('error',Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as picture:
                if picture.format not in ('PNG','JPEG') or picture.format!=('PNG' if mime=='image/png' else 'JPEG'):
                    raise ValueError()
                if picture.width*picture.height>16000000 or max(picture.size)>8192: raise ValueError()
                picture.load()
                picture=ImageOps.exif_transpose(picture)
                clean=Image.new('RGBA' if mime=='image/png' else 'RGB',picture.size)
                clean.paste(picture.convert(clean.mode))
                output=io.BytesIO();clean.save(output,format='PNG' if mime=='image/png' else 'JPEG')
                result=output.getvalue()
                if len(result)>MAX_BYTES: raise ValueError()
                return result,None
    if mime=='audio/wav':
        with wave.open(io.BytesIO(raw),'rb') as audio:
            if audio.getnchannels() not in (1,2) or audio.getsampwidth() not in (1,2,3,4): raise ValueError()
            seconds=audio.getnframes()/audio.getframerate()
            if len(audio.readframes(audio.getnframes()))!=audio.getnframes()*audio.getnchannels()*audio.getsampwidth():raise ValueError()
    elif mime=='audio/mpeg': seconds=MP3(io.BytesIO(raw)).info.length
    else: raise ValueError()
    if not math.isfinite(seconds) or not 0<seconds<=1800: raise ValueError()
    return raw,seconds


def attach_imports(app,queue,store):
    slots=asyncio.Semaphore(2)

    @app.post('/api/v1/presentation-assets',status_code=201)
    async def upload(request:Request,operation_id:UUID,
        owner_sub:str=Query(pattern=r'^user/[a-z0-9]+(?:[_-][a-z0-9]+)*$',max_length=128),
        campaign_ref:str=Query(pattern=r'^campaign/[a-z0-9]+(?:[_-][a-z0-9]+)*$',max_length=128),
        universe_ref:str=Query(pattern=r'^codex:universe/[a-z0-9]+(?:[_-][a-z0-9]+)*$',max_length=128),
        kind:Literal['scene','music','voice']='scene',title:str=Query(min_length=1,max_length=200),
        credit:str=Query(default='',max_length=1000),lang:Literal['fr','en']='fr',principal=Depends(generate_principal)):
        if principal.get('token_use')!='service' or principal.get('sub')!='service/table':raise HTTPException(403)
        async def authorize():
            if principal.get('exp',0)<=time():raise HTTPException(401)
            if principal.get('campaigns',{}).get(campaign_ref)!='gm' or await queue.visibility.current(principal,campaign_ref)!='gm':raise HTTPException(403)
            owner={'sub':owner_sub,'token_use':'user','campaigns':{campaign_ref:'gm'}}
            if await queue.visibility.current(owner,campaign_ref)!='gm':raise HTTPException(403)
            if await queue.visibility.current(principal,campaign_ref)!='gm':raise HTTPException(403)
            if principal.get('exp',0)<=time():raise HTTPException(401)
        await authorize()
        if slots.locked():raise HTTPException(429)
        async with slots:
            mime=request.headers.get('content-type','').split(';')[0].lower()
            if mime not in (('image/png','image/jpeg') if kind=='scene' else ('audio/wav','audio/mpeg')):raise HTTPException(422)
            raw=bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw)>min(MAX_BYTES,store.settings.max_asset_bytes):raise HTTPException(413)
            original_hash=hashlib.sha256(raw).hexdigest()
            try: content,duration=await run_in_threadpool(normalized,bytes(raw),mime)
            except Exception:raise HTTPException(422) from None
            await authorize()
            ident='asset/'+str(uuid5(NAMESPACE_URL,'presentation/'+owner_sub+'/'+str(operation_id)))
            fingerprint=hashlib.sha256(json.dumps([original_hash,mime,owner_sub,campaign_ref,universe_ref,kind,title,credit,lang],ensure_ascii=False).encode()).hexdigest()
            with Session(store.engine) as db:
                old=db.get(Asset,ident)
                if old:
                    if old.request_fingerprint!=fingerprint:raise HTTPException(409)
                    return {'asset_ref':'media:'+old.id,'label':old.title.get(lang) or title,'type':old.type,'mime':old.mime}
                count,size=db.exec(select(func.count(),func.coalesce(func.sum(Asset.size_bytes),0)).where(Asset.campaign_ref==campaign_ref,Asset.provider=='upload')).one()
                if count>=100 or size+len(content)>256*1024*1024:raise HTTPException(429)
            asset=store.create(content,id=ident,type=kind,mime=mime,request_fingerprint=fingerprint,
                universe_ref=universe_ref,campaign_ref=campaign_ref,owner_sub=owner_sub,
                title={'en':title if lang=='en' else None,'fr':title if lang=='fr' else None},provider='upload',
                cost_amount=Decimal('0'),lang=lang,provenance={'license':'User-provided','attribution':credit or title},
                generation_parameters={'duration_seconds':duration,'imported':True})
            return {'asset_ref':'media:'+asset.id,'label':title,'type':kind,'mime':mime}

    @app.post('/api/v1/preparation-assets',status_code=201)
    async def preparation_upload(request:Request,operation_id:UUID,
        universe_ref:str=Query(pattern=r'^codex:universe/[a-z0-9]+(?:[_-][a-z0-9]+)*$',max_length=128),
        kind:Literal['scene','music','voice']='scene',title:str=Query(min_length=1,max_length=200),
        credit:str=Query(default='',max_length=1000),lang:Literal['fr','en']='fr',principal=Depends(authenticated_principal)):
        """Creator's replacement of a prepared element (CDC Préparation, PS-5), sent by the codex Studio: a
        universe-level preparation asset owned by the calling service, never readable by a campaign or a player."""
        if not preparing(principal,None):raise HTTPException(403)
        async def authorize():
            if principal.get('exp',0)<=time():raise HTTPException(401)
            try:
                if await queue.authorize(principal,None)!='prepare':raise HTTPException(403)
            except JobError as exc:
                raise HTTPException(503 if exc.code=='hub_unavailable' else 403) from None
        await authorize()
        if slots.locked():raise HTTPException(429)
        async with slots:
            mime=request.headers.get('content-type','').split(';')[0].lower()
            if mime not in (('image/png','image/jpeg') if kind=='scene' else ('audio/wav','audio/mpeg')):raise HTTPException(422)
            raw=bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw)>min(MAX_BYTES,store.settings.max_asset_bytes):raise HTTPException(413)
            original_hash=hashlib.sha256(raw).hexdigest()
            try: content,duration=await run_in_threadpool(normalized,bytes(raw),mime)
            except Exception:raise HTTPException(422) from None
            await authorize()
            owner=principal['sub']
            ident='asset/'+str(uuid5(NAMESPACE_URL,'preparation/'+owner+'/'+str(operation_id)))
            fingerprint=hashlib.sha256(json.dumps(['preparation',original_hash,mime,owner,universe_ref,kind,title,credit,lang],ensure_ascii=False).encode()).hexdigest()
            with Session(store.engine) as db:
                old=db.get(Asset,ident)
                if old:
                    if old.request_fingerprint!=fingerprint:raise HTTPException(409)
                    return {'asset_ref':'media:'+old.id,'label':old.title.get(lang) or title,'type':old.type,'mime':old.mime}
                count,size=db.exec(select(func.count(),func.coalesce(func.sum(Asset.size_bytes),0)).where(
                    Asset.universe_ref==universe_ref,Asset.campaign_ref==None,Asset.provider=='upload')).one()
                if count>=500 or size+len(content)>1024*1024*1024:raise HTTPException(429)
            asset=store.create(content,id=ident,type=kind,mime=mime,request_fingerprint=fingerprint,
                universe_ref=universe_ref,campaign_ref=None,owner_sub=owner,
                title={'en':title if lang=='en' else None,'fr':title if lang=='fr' else None},provider='upload',
                cost_amount=Decimal('0'),lang=lang,provenance={'license':'User-provided','attribution':{'en':credit or title,'fr':credit or title}},
                generation_parameters={'duration_seconds':duration,'imported':True,'preparation':True})
            return {'asset_ref':'media:'+asset.id,'label':title,'type':kind,'mime':mime}

    cutting=asyncio.Lock()

    @app.post('/api/v1/preparation-assets/{ident}/token',status_code=201)
    async def preparation_token(ident:UUID,request:Request,principal=Depends(authenticated_principal)):
        """Portrait sans fond, jeton de la battlemap (CDC identité des PNJ, ID-12), demandé par le codex à la
        confirmation d'un portrait : fait par le PC de calcul local seulement (rembg, coût nul), sans repli payant.
        Asset de préparation de l'univers comme le portrait ; une seconde demande rend le même jeton."""
        if not preparing(principal,None):raise HTTPException(403)
        try:
            if await queue.authorize(principal,None)!='prepare':raise HTTPException(403)
        except JobError as exc:
            raise HTTPException(503 if exc.code=='hub_unavailable' else 403) from None
        source=store.get(str(ident),principal)
        # Seulement une image de préparation de l'univers : jamais une image de campagne lue au titre d'un rôle de MJ.
        if source is None or source.campaign_ref is not None or source.generation_parameters.get('preparation') is not True:
            raise HTTPException(404)
        if not source.mime.startswith('image/'):raise HTTPException(422)
        cutter=request.app.state.cutout
        async with cutting:
            state=await cutter.state() if cutter is not None else 'unavailable'
            if state!='ready':raise JobError('cutout_outdated' if state=='outdated' else 'cutout_unavailable')
            model=await cutter.model() or ''
            token_id='asset/'+str(uuid5(NAMESPACE_URL,'token/'+source.id+'/'+model))
            with Session(store.engine) as db:old=db.get(Asset,token_id)
            if old is None:
                def as_png():
                    with Image.open(store.blob_path(source)) as picture:
                        output=io.BytesIO();picture.save(output,format='PNG')
                        return output.getvalue(),picture.size
                try:picture,size=await run_in_threadpool(as_png)
                except Exception:raise HTTPException(422) from None
                try:result=await cutter.cutout(picture)
                except ProviderError:raise JobError('cutout_failed') from None
                def checked():
                    with Image.open(io.BytesIO(result)) as cut:
                        if cut.format!='PNG' or cut.size!=size or cut.mode!='RGBA':raise ValueError()
                        if cut.getextrema()[3][0]==255:raise ValueError()  # rien de transparent : pas détouré
                    content,_=normalized(result,'image/png')
                    return content
                try:content=await run_in_threadpool(checked)
                except Exception:raise JobError('cutout_invalid') from None
                old=store.create(content,id=token_id,type='portrait',mime='image/png',
                    request_fingerprint=hashlib.sha256(('token/'+source.id+'/'+model).encode()).hexdigest(),
                    universe_ref=source.universe_ref,campaign_ref=None,owner_sub=principal['sub'],title=source.title,
                    provider=cutter.name,model=model,cost_amount=Decimal('0'),lang=source.lang,
                    provenance={**source.provenance,'derived_from':'media:'+source.id},
                    generation_parameters={'preparation':True,'token_of':'media:'+source.id})
        return {'asset_ref':'media:'+old.id,'mime':old.mime,'model':old.model,'token_of':'media:'+source.id}

    from rpg_media.core.visibility import VisibilityChange
    from pydantic import Field
    class SharedVisibility(VisibilityChange):
        owner_sub:str=Field(pattern=r'^user/[a-z0-9]+(?:[_-][a-z0-9]+)*$',max_length=128)
        campaign_ref:str=Field(pattern=r'^campaign/[a-z0-9]+(?:[_-][a-z0-9]+)*$',max_length=128)

    @app.patch('/api/v1/presentation-assets/{ident}/visibility')
    async def reveal(ident:UUID,body:SharedVisibility,principal=Depends(generate_principal)):
        if principal.get('token_use')!='service' or principal.get('sub')!='service/table':raise HTTPException(403)
        async def authorize():
            if principal.get('exp',0)<=time():raise HTTPException(401)
            if principal.get('campaigns',{}).get(body.campaign_ref)!='gm' or await queue.visibility.current(principal,body.campaign_ref)!='gm':raise HTTPException(403)
            owner={'sub':body.owner_sub,'token_use':'user','campaigns':{body.campaign_ref:'gm'}}
            if await queue.visibility.current(owner,body.campaign_ref)!='gm':raise HTTPException(403)
            if await queue.visibility.current(principal,body.campaign_ref)!='gm':raise HTTPException(403)
            if principal.get('exp',0)<=time():raise HTTPException(401)
        await authorize()
        with Session(store.engine) as db:asset=db.get(Asset,'asset/'+str(ident))
        if asset is None or asset.campaign_ref!=body.campaign_ref:raise HTTPException(404)
        return await queue.visibility.change(str(ident),body,principal,authorize=authorize)
