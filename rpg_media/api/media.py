from datetime import timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlmodel import Session, col, select

from rpg_media.core.auth import generate_principal, read_principal
from rpg_media.core.jobs import CampaignPolicyPatch, Generation, JobError
from rpg_media.core.models import Asset, BudgetReservation
from rpg_media.core.personal import PersonalInput
from rpg_media.core.ownership import (CharacterPortraitCheck, CharacterPortraitProof,
    CharacterPortraitGeneration, CharacterRevealedPortraitCheck, CharacterRevealedPortraitProof,
    CharacterRevealedPortraitBatch, CharacterRevealedPortraitBatchProof,
    character_portrait_job, character_portrait_owner, submit_character_portrait, verify_character_portrait,
    CharacterPortraitRestyle, restyle_character_portrait,
    verify_character_revealed_portrait, character_revealed_portraits_status)
from rpg_media.core.universe_maps import (UniverseMapCheck, UniverseMapGeneration, UniverseWallDetection,
    detect_universe_walls, submit_universe_map, universe_map_asset, universe_map_job)
from rpg_media.core.visibility import VisibilityChange
from rpg_media.core.styles import FORMATS
from rpg_media.providers.images import ImageRequest
from rpg_media.providers.speech import SpeechRequest
from rpg_media.providers.animation import AnimationRequest
from rpg_media.providers.music import MusicRequest
from rpg_media.providers.sound_banks import SoundRequest
from .views import AssetPage, JobView, StylePage


class ImageGeneration(Generation):
    image: ImageRequest
    speech: None = None
    provider: str = Field(default="openrouter-image",min_length=1,max_length=100)


class SpeechGeneration(Generation):
    speech: SpeechRequest
    image: None = None
    # "default": Piper when the operator configured it, otherwise the approved OpenRouter list.
    provider: str = Field(default="default",min_length=1,max_length=100)


class SoundGeneration(Generation):
    sound: SoundRequest
    image: None = None
    speech: None = None
    # "default": the configured sound banks (operator catalog, then Freesound).
    provider: str = Field(default="default",min_length=1,max_length=100)


class AnimationGeneration(Generation):
    animation: AnimationRequest
    image: None = None
    speech: None = None
    sound: None = None
    music: None = None
    # "default": le serveur GPU local (LivePortrait), seul fournisseur réel ; fake-animation pour les tests.
    provider: str = Field(default="default",min_length=1,max_length=100)


class MusicGeneration(Generation):
    music: MusicRequest
    image: None = None
    speech: None = None
    sound: None = None
    # "default": the local GPU server (ACE-Step 1.5), the only real music provider; fake-music for tests.
    provider: str = Field(default="default",min_length=1,max_length=100)


def campaign_reference(campaign_id):
    import re
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,191}",campaign_id):
        raise HTTPException(422)
    return "campaign/"+campaign_id


def timestamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00","Z")


def asset_view(asset, lang="en", principal=None):
    data=asset.model_dump(exclude={"prompt","owner_sub","generation_parameters","request_fingerprint"})
    data['created_at']=timestamp(asset.created_at)
    payer = asset.generation_parameters.get('payer')
    personal_cost = payer == 'personal' or (payer != 'platform' and asset.cost_amount > 0)
    private = personal_cost and not (principal and principal.get('token_use') == 'user' and principal.get('sub') == asset.owner_sub)
    data['cost_amount']=None if private else str(asset.cost_amount)
    data['cost_status']='private' if private else 'known'
    data['url']=f"/api/v1/assets/{asset.id.removeprefix('asset/')}/file"
    data['display_title']=asset.title.get(lang) or asset.title.get('en')
    # DAU-8 : version de la fiche de l'univers suivie par l'image (jamais son texte) ; None : la charte commune.
    used=asset.generation_parameters.get('art_direction')
    # Précision seule (lot 3, fiche vide) : rien, son existence ne sort pas non plus.
    data['art_direction']={'revision':used['revision'],'source':used['source']} if used and used.get('revision') is not None else None
    return data


class ArtDirectionsRead(BaseModel):
    """Changement de style (direction artistique par univers, lot 4) : révisions de fiche de plusieurs images d'un univers."""
    model_config=ConfigDict(extra='forbid')
    universe_ref:str=Field(pattern=r'^codex:universe/[a-z0-9]+(?:[_-][a-z0-9]+)*$',max_length=300)
    asset_ids:list[str]=Field(max_length=500)

    @field_validator('asset_ids')
    @classmethod
    def canonical(cls,values):
        return ['asset/'+str(UUID(value.removeprefix('asset/'))) if value.startswith('asset/') else value for value in values]


def art_direction_used(asset):
    """Révision de la fiche, fiche lue et révision de la précision de l'élément (DAU-8, lot 3), jamais leur texte."""
    used=asset.generation_parameters.get('art_direction')
    if not isinstance(used,dict):
        return None
    precision=used.get('precision') if isinstance(used.get('precision'),dict) else {}
    return {'revision':used.get('revision'),'source':used.get('source'),'precision_revision':precision.get('revision')}


class Regeneration(BaseModel):
    model_config=ConfigDict(extra='forbid')
    # Campagne attendue : un job d'une autre campagne répond 404, sans rien relancer.
    campaign_ref:str|None=Field(default=None,pattern=r'^campaign/[a-zA-Z0-9_-]+$',max_length=200)


def job_view(job,queue):
    with Session(queue.store.engine) as session:
        reservation=session.get(BudgetReservation,job.id)
    result={"id":job.id,"status":job.status,"asset_ids":job.asset_ids,"error_code":job.error_code,
            "created_at":timestamp(job.created_at),"updated_at":timestamp(job.updated_at),
            "provider":job.request['provider_name'],"model":job.request['model'],
            "cost_estimate":{"amount":str(Decimal(reservation.estimated_eur_micros)/1000000),"currency":"EUR"},
            "priority":"anticipated" if job.priority > 0 else "background" if job.priority < 0 and job.request.get('kind')=='image' else "normal"}
    if job.request.get("regenerated_by"):
        result["regenerated_by"]=job.request["regenerated_by"]
    if job.request.get("personal_model_id"):
        result["cost_estimate"] = {"amount": None, "currency": "USD", "basis": "unknown"}
    if job.request.get('kind')=='speech':
        result['segments']=[{'index':index,'text':segment['text'],'asset_id':asset_id,
                            'url':f"/api/v1/assets/{asset_id.removeprefix('asset/')}/file"}
            for index,(segment,asset_id) in enumerate(zip(job.request['segments'],job.asset_ids))] if job.status=='done' else []
    return result


def styles_view(queue,universe_ref=None,type=None,lang='en',limit=50,offset=0):
    formats={key:list(value) for key,value in FORMATS.items() if type is None or key==type}
    choices=queue.styles.list(universe_ref,type)
    # Overrides replace presets for the same id in the selected universe.
    styles={style.id:style for style in choices}
    items=[{'id':style.id,'name':style.name,'display_name':style.name[lang] or style.name['en'],
            'version':style.version,'universe_ref':style.universe_ref,'formats':formats}
            for style in sorted(styles.values(),key=lambda s:s.id)]
    return {'items':items[offset:offset+limit],'total':len(items),'limit':limit,'offset':offset}


def register_routes(app, queue, store):
    from .imports import attach_imports
    attach_imports(app,queue,store)
    @app.post('/api/v1/character-portraits/choices')
    async def character_portrait_choices(body: CharacterPortraitCheck, response: Response,
            limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
            principal=Depends(read_principal)):
        await character_portrait_owner(body, principal, queue)
        from rpg_media.core.models import Asset, Job
        with Session(store.engine) as session:
            candidates = session.exec(select(Asset).where(Asset.owner_sub==body.owner_sub,
                Asset.campaign_ref==body.campaign_ref, Asset.type=='portrait',
                Asset.mime.in_(['image/png','image/jpeg'])).order_by(Asset.id).limit(10001)).all()
            if len(candidates)>10000: raise HTTPException(503)
            visible=[]
            for asset in candidates:
                jobs=session.exec(select(Job).where(Job.owner_sub==body.owner_sub,
                    Job.campaign_ref==body.campaign_ref, Job.request_fingerprint==asset.request_fingerprint,
                    Job.status=='done')).all()
                if any(asset.id in job.asset_ids for job in jobs):
                    title=next((asset.title[key] for key in ('fr','en') if isinstance(asset.title.get(key),str) and asset.title[key]),None)
                    visible.append({'asset_ref':'media:'+asset.id,
                        'label':(title or 'Portrait du '+asset.created_at.strftime('%d/%m/%Y'))[:200]})
        response.headers['Cache-Control']='no-store'
        return {'items':visible[offset:offset+limit],'total':len(visible),'limit':limit,'offset':offset}

    @app.post('/api/v1/character-portraits/jobs', status_code=202,
              response_model=JobView, response_model_exclude_unset=True)
    async def character_portrait_generate(body:CharacterPortraitGeneration,response:Response,
                                          principal=Depends(generate_principal)):
        job = await submit_character_portrait(body, principal, queue)
        response.headers['Cache-Control'] = 'no-store'
        return job_view(job, queue)

    @app.post('/api/v1/character-portraits/restyle', status_code=202,
              response_model=JobView, response_model_exclude_unset=True)
    async def character_portrait_restyle(body:CharacterPortraitRestyle,response:Response,
                                         principal=Depends(generate_principal)):
        job = await restyle_character_portrait(body, principal, queue)
        response.headers['Cache-Control'] = 'no-store'
        return job_view(job, queue)

    @app.post('/api/v1/character-portraits/jobs/{ident}/status',
              response_model=JobView, response_model_exclude_unset=True)
    async def character_portrait_status(ident:UUID,body:CharacterPortraitCheck,response:Response,
                                        principal=Depends(read_principal)):
        job = await character_portrait_job(ident, body, principal, queue)
        response.headers['Cache-Control'] = 'no-store'
        return job_view(job, queue)

    @app.post('/api/v1/assets/{ident}/character-portrait-file')
    async def character_portrait_file(ident:UUID,body:CharacterPortraitCheck,
                                      principal=Depends(read_principal)):
        await verify_character_portrait(ident, body, principal, queue)
        from rpg_media.core.models import Asset
        with Session(store.engine) as session:
            asset = session.get(Asset, 'asset/' + str(ident))
        if asset is None or asset.size_bytes < 1 or asset.size_bytes > min(store.settings.max_asset_bytes, 20*1024*1024):
            raise HTTPException(404)
        path = store.blob_path(asset)
        if not path.is_file() or path.stat().st_size != asset.size_bytes:
            raise HTTPException(404)
        return FileResponse(path, media_type=asset.mime, headers={
            'Cache-Control':'no-store', 'Vary':'Authorization', 'X-Content-Type-Options':'nosniff'})

    @app.post('/api/v1/assets/{ident}/verify-character-portrait', response_model=CharacterPortraitProof)
    async def character_portrait(ident:UUID,body:CharacterPortraitCheck,response:Response,principal=Depends(read_principal)):
        response.headers['Cache-Control']='no-store'
        return await verify_character_portrait(ident,body,principal,queue)

    @app.post('/api/v1/assets/{ident}/character-revealed-portrait-status',
              response_model=CharacterRevealedPortraitProof)
    async def character_revealed_portrait_status(ident:UUID, body:CharacterRevealedPortraitCheck,
                                                response:Response, principal=Depends(read_principal)):
        asset = await verify_character_revealed_portrait(ident, body, principal, queue)
        response.headers['Cache-Control'] = 'no-store'
        return {'asset_ref':'media:' + asset.id, 'revealed':True}

    @app.post('/api/v1/character-revealed-portraits/status',
              response_model=CharacterRevealedPortraitBatchProof)
    async def character_revealed_portraits_batch(body:CharacterRevealedPortraitBatch,
                                                 response:Response, principal=Depends(read_principal)):
        result = await character_revealed_portraits_status(body, principal, queue)
        response.headers['Cache-Control'] = 'no-store'
        return result

    @app.post('/api/v1/assets/{ident}/character-revealed-portrait-file')
    async def character_revealed_portrait_file(ident:UUID, body:CharacterRevealedPortraitCheck,
                                              principal=Depends(read_principal)):
        asset = await verify_character_revealed_portrait(ident, body, principal, queue)
        if asset.size_bytes < 1 or asset.size_bytes > min(store.settings.max_asset_bytes, 20*1024*1024):
            raise HTTPException(404)
        try:
            path = store.blob_path(asset)
        except ValueError:
            raise HTTPException(404) from None
        if not path.is_file() or path.stat().st_size != asset.size_bytes:
            raise HTTPException(404)
        return FileResponse(path, media_type=asset.mime, headers={
            'Cache-Control':'no-store', 'Vary':'Authorization', 'X-Content-Type-Options':'nosniff'})

    @app.post('/api/v1/universe-maps/jobs', status_code=202, response_model=JobView, response_model_exclude_unset=True)
    async def universe_map_generate(body:UniverseMapGeneration, response:Response, principal=Depends(generate_principal)):
        job = await submit_universe_map(body, principal, queue)
        response.headers['Cache-Control'] = 'no-store'
        return job_view(job, queue)

    @app.post('/api/v1/universe-maps/jobs/{ident}/status', response_model=JobView, response_model_exclude_unset=True)
    async def universe_map_status(ident:UUID, body:UniverseMapCheck, response:Response, principal=Depends(read_principal)):
        job = await universe_map_job(ident, body, principal, queue)
        response.headers['Cache-Control'] = 'no-store'
        return job_view(job, queue)

    @app.post('/api/v1/universe-maps/jobs/{job_ident}/assets/{ident}/file')
    async def universe_map_file(job_ident:UUID, ident:UUID, body:UniverseMapCheck, principal=Depends(read_principal)):
        asset = await universe_map_asset(ident, job_ident, body, principal, queue)
        if asset.size_bytes < 1 or asset.size_bytes > min(store.settings.max_asset_bytes, 20*1024*1024):
            raise HTTPException(404)
        try:
            path = store.blob_path(asset)
        except ValueError:
            raise HTTPException(404) from None
        if not path.is_file() or path.stat().st_size != asset.size_bytes:
            raise HTTPException(404)
        return FileResponse(path, media_type=asset.mime, headers={
            'Cache-Control':'no-store', 'Vary':'Authorization', 'X-Content-Type-Options':'nosniff'})

    @app.post('/api/v1/universe-maps/walls')
    async def universe_map_walls(body:UniverseWallDetection, response:Response, principal=Depends(generate_principal)):
        """Murs et portes proposés sur l'image d'une carte du codex (CDC Murs, lot 2) ; rien n'est enregistré."""
        response.headers['Cache-Control'] = 'no-store'
        return await detect_universe_walls(body, principal, queue, app.state.wall_detector)

    @app.get('/api/v1/personal-models')
    async def personal_list(response:Response,principal=Depends(read_principal)):
        response.headers['Cache-Control']='no-store'
        return await queue.list_personal(principal)

    @app.post('/api/v1/personal-models',status_code=201)
    async def personal_create(body:PersonalInput,response:Response,principal=Depends(generate_principal)):
        response.headers['Cache-Control']='no-store'
        return await queue.save_personal(body,principal)

    @app.put('/api/v1/personal-models/{ident}')
    async def personal_update(ident:UUID,body:PersonalInput,response:Response,principal=Depends(generate_principal)):
        response.headers['Cache-Control']='no-store'
        return await queue.save_personal(body,principal,str(ident))

    @app.delete('/api/v1/personal-models/{ident}')
    async def personal_delete(ident:UUID,response:Response,principal=Depends(generate_principal)):
        response.headers['Cache-Control']='no-store'
        return await queue.delete_personal(str(ident),principal)

    @app.get('/api/v1/campaigns/{campaign_id}/media-policy')
    async def get_policy(campaign_id:str,response:Response,principal=Depends(read_principal)):
        campaign=campaign_reference(campaign_id)
        response.headers['Cache-Control']='no-store'
        return await queue.get_policy(campaign,principal)

    @app.patch('/api/v1/campaigns/{campaign_id}/media-policy')
    async def patch_policy(campaign_id:str,body:CampaignPolicyPatch,response:Response,principal=Depends(generate_principal)):
        campaign=campaign_reference(campaign_id)
        response.headers['Cache-Control']='no-store'
        return await queue.patch_policy(campaign,body,principal)

    @app.post('/api/v1/images',status_code=202,response_model=JobView,response_model_exclude_unset=True)
    async def image(body:ImageGeneration,response:Response,principal=Depends(generate_principal)):
        job=await queue.submit(body,principal)
        response.headers['Location']=f"/api/v1/jobs/{job.id.removeprefix('job/')}"
        response.headers['Cache-Control']='no-store'
        return job_view(job,queue)

    @app.post('/api/v1/speech',status_code=202,response_model=JobView,response_model_exclude_unset=True)
    async def speech(body:SpeechGeneration,response:Response,principal=Depends(generate_principal)):
        job=await queue.submit(body,principal)
        response.headers['Location']=f"/api/v1/jobs/{job.id.removeprefix('job/')}"
        response.headers['Cache-Control']='no-store'
        return job_view(job,queue)

    @app.post('/api/v1/sounds',status_code=202,response_model=JobView,response_model_exclude_unset=True)
    async def sound(body:SoundGeneration,response:Response,principal=Depends(generate_principal)):
        job=await queue.submit(body,principal)
        response.headers['Location']=f"/api/v1/jobs/{job.id.removeprefix('job/')}"
        response.headers['Cache-Control']='no-store'
        return job_view(job,queue)

    @app.post('/api/v1/music',status_code=202,response_model=JobView,response_model_exclude_unset=True)
    async def music(body:MusicGeneration,response:Response,principal=Depends(generate_principal)):
        job=await queue.submit(body,principal)
        response.headers['Location']=f"/api/v1/jobs/{job.id.removeprefix('job/')}"
        response.headers['Cache-Control']='no-store'
        return job_view(job,queue)

    @app.post('/api/v1/animations',status_code=202,response_model=JobView,response_model_exclude_unset=True)
    async def animate(body:AnimationGeneration,response:Response,principal=Depends(generate_principal)):
        job=await queue.submit(body,principal)
        response.headers['Location']=f"/api/v1/jobs/{job.id.removeprefix('job/')}"
        response.headers['Cache-Control']='no-store'
        return job_view(job,queue)

    @app.get('/api/v1/jobs/{ident}',response_model=JobView,response_model_exclude_unset=True)
    async def job(ident:UUID,response:Response,wait_seconds:int=Query(default=0,ge=0,le=30),principal=Depends(read_principal)):
        result=await queue.wait(str(ident),principal,wait_seconds)
        if result is None:
            raise HTTPException(404)
        response.headers['Cache-Control']='no-store'
        return job_view(result,queue)

    @app.post('/api/v1/jobs/{ident}/cancel',response_model=JobView,response_model_exclude_unset=True)
    async def cancel(ident:UUID,response:Response,principal=Depends(generate_principal)):
        job=await queue.cancel(str(ident),principal)
        if job is None:
            raise HTTPException(404)
        response.headers['Cache-Control']='no-store'
        return job_view(job,queue)

    @app.post('/api/v1/jobs/{ident}/regenerate',status_code=202,response_model=JobView,response_model_exclude_unset=True)
    async def regenerate(ident:UUID,response:Response,body:Regeneration|None=None,principal=Depends(generate_principal)):
        campaign=body.campaign_ref if body else None
        # La table relance au nom du MJ d'une seule partie : elle nomme toujours la campagne attendue.
        if principal.get('sub')=='service/table' and campaign is None:
            raise HTTPException(422)
        try:
            job=await queue.regenerate(str(ident),principal,campaign_ref=campaign)
        except JobError as exc:
            if exc.code=='not_found':
                raise HTTPException(404) from None
            raise
        response.headers['Location']=f"/api/v1/jobs/{job.id.removeprefix('job/')}"
        response.headers['Cache-Control']='no-store'
        return job_view(job,queue)

    @app.patch('/api/v1/assets/{ident}/visibility')
    async def set_visibility(ident:UUID,body:VisibilityChange,response:Response,principal=Depends(generate_principal)):
        # La table révèle l'image d'une diffusion publique demandée par le MJ ; elle ne cache jamais rien.
        if principal.get('sub')=='service/table' and body.revealed is not True:
            raise HTTPException(403)
        response.headers['Cache-Control']='no-store'
        return await queue.visibility.change(str(ident),body,principal)

    @app.get('/api/v1/assets',response_model=AssetPage)
    async def assets(response:Response,universe_ref:str|None=Query(default=None,max_length=300),
               campaign_ref:str|None=Query(default=None,max_length=200),
               type:Literal['portrait','scene','battlemap','cover','map','item','voice','music','animation']|None=None,
               revealed:bool|None=None,
               lang:Literal['en','fr']='en',limit:int=Query(default=50,ge=1,le=200),offset:int=Query(default=0,ge=0),
               principal=Depends(read_principal)):
        actor = await queue.visibility.read_actor(principal)
        items,total=store.list(actor,universe_ref=universe_ref,campaign_ref=campaign_ref,type=type,revealed=revealed,
                               limit=limit,offset=offset)
        response.headers['Cache-Control']='no-store'
        return {"items":[asset_view(asset,lang,principal) for asset in items],"total":total,"limit":limit,"offset":offset}

    @app.post('/api/v1/assets/art-directions')
    def art_directions(body:ArtDirectionsRead,response:Response,principal=Depends(read_principal)):
        """Réservée au codex (`service/codex`), qui montre au créateur les images de son univers au style précédent : seules
        les images de cet univers répondent, avec des révisions, jamais un texte de fiche ni de précision."""
        if principal.get('token_use')!='service' or principal.get('sub')!='service/codex':
            raise HTTPException(403)
        response.headers['Cache-Control']='no-store'
        wanted=[value for value in dict.fromkeys(body.asset_ids) if value.startswith('asset/')]
        with Session(store.engine) as session:
            assets=session.exec(select(Asset).where(col(Asset.id).in_(wanted),Asset.universe_ref==body.universe_ref)).all() if wanted else []
        return {"items":{asset.id:art_direction_used(asset) for asset in assets}}

    @app.get('/api/v1/styles',response_model=StylePage)
    def styles(response:Response,universe_ref:str|None=Query(default=None,max_length=300),
               type:Literal['portrait','scene','battlemap','cover','map','item']|None=None,lang:Literal['en','fr']='en',
               limit:int=Query(default=50,ge=1,le=200),offset:int=Query(default=0,ge=0),principal=Depends(read_principal)):
        response.headers['Cache-Control']='no-store'
        return styles_view(queue,universe_ref,type,lang,limit,offset)
