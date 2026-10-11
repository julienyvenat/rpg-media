from datetime import timezone
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Query, Response
from pydantic import Field

from rpg_media.core.auth import generate_principal, read_principal
from rpg_media.core.jobs import Generation
from rpg_media.providers.images import ImageRequest
from rpg_media.providers.speech import SpeechRequest


class ImageGeneration(Generation):
    image: ImageRequest
    speech: None = None
    provider: str = Field(default="fake-image",min_length=1,max_length=100)


class SpeechGeneration(Generation):
    speech: SpeechRequest
    image: None = None
    provider: str = Field(default="fake-speech",min_length=1,max_length=100)


def timestamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00","Z")


def asset_view(asset, lang="en"):
    data=asset.model_dump(exclude={"prompt","owner_sub","generation_parameters","request_fingerprint"})
    data['created_at']=timestamp(asset.created_at)
    data['cost_amount']=str(asset.cost_amount)
    data['url']=f"/api/v1/assets/{asset.id.removeprefix('asset/')}/file"
    data['display_title']=asset.title.get(lang) or asset.title.get('en')
    return data


def job_view(job):
    return {"id":job.id,"status":job.status,"asset_ids":job.asset_ids,"error_code":job.error_code,
            "created_at":timestamp(job.created_at),"updated_at":timestamp(job.updated_at)}


def register_routes(app, queue, store):
    @app.post('/api/v1/images',status_code=202)
    async def image(body:ImageGeneration,response:Response,principal=Depends(generate_principal)):
        job=await queue.submit(body,principal)
        response.headers['Location']=f"/api/v1/jobs/{job.id.removeprefix('job/')}"
        response.headers['Cache-Control']='no-store'
        return job_view(job)

    @app.post('/api/v1/speech',status_code=202)
    async def speech(body:SpeechGeneration,response:Response,principal=Depends(generate_principal)):
        job=await queue.submit(body,principal)
        response.headers['Location']=f"/api/v1/jobs/{job.id.removeprefix('job/')}"
        response.headers['Cache-Control']='no-store'
        return job_view(job)

    @app.get('/api/v1/jobs/{ident}')
    async def job(ident:UUID,response:Response,wait_seconds:int=Query(default=0,ge=0,le=30),principal=Depends(read_principal)):
        result=await queue.wait(str(ident),principal,wait_seconds)
        if result is None:
            raise HTTPException(404)
        response.headers['Cache-Control']='no-store'
        return job_view(result)

    @app.get('/api/v1/assets')
    def assets(response:Response,universe_ref:str|None=Query(default=None,max_length=300),
               type:Literal['portrait','scene','battlemap','cover','voice']|None=None,
               lang:Literal['en','fr']='en',limit:int=Query(default=50,ge=1,le=200),offset:int=Query(default=0,ge=0),
               principal=Depends(read_principal)):
        items,total=store.list(principal,universe_ref=universe_ref,type=type,limit=limit,offset=offset)
        response.headers['Cache-Control']='no-store'
        return {"items":[asset_view(asset,lang) for asset in items],"total":total,"limit":limit,"offset":offset}
