"""Narrow server-to-server portrait ownership proof, independent of visibility."""
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from sqlmodel import Session, select

from .models import Asset, Job
from .jobs import Generation, JobError
from rpg_media.providers.images import ImageRequest
from rpg_media.providers.registry import image_provider_key


class CharacterPortraitCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    owner_sub: StrictStr = Field(max_length=128, pattern=r'^user/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
    campaign_ref: StrictStr | None = Field(..., max_length=128, pattern=r'^campaign/[a-z0-9]+(?:[_-][a-z0-9]+)*$')


class CharacterPortraitProof(BaseModel):
    asset_ref: str
    valid: bool


class CharacterRevealedPortraitCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    viewer_sub: StrictStr = Field(max_length=128, pattern=r'^user/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
    campaign_ref: StrictStr = Field(max_length=128, pattern=r'^campaign/[a-z0-9]+(?:[_-][a-z0-9]+)*$')


class CharacterRevealedPortraitProof(BaseModel):
    asset_ref: str
    revealed: bool


class CharacterPortraitGeneration(CharacterPortraitCheck):
    image: ImageRequest


async def character_portrait_owner(body, principal, queue, *, generate=False):
    if principal.get('token_use') != 'service' or principal.get('sub') != 'service/characters':
        raise HTTPException(403)
    if generate and 'media:generate' not in principal.get('scope', []):
        raise HTTPException(403)
    current = queue.visibility.current
    if await current(principal, None) != 'active':
        raise HTTPException(403)
    campaign = body.campaign_ref
    if campaign is not None:
        claimed = principal.get('campaigns', {}).get(campaign)
        if claimed != 'gm' or await current(principal, campaign) != 'gm':
            raise HTTPException(403)
    owner = {'sub': body.owner_sub, 'token_use': 'user', 'campaigns': {}, 'scope': ['media:generate', 'media:read']}
    if await current(owner, None) != 'active':
        raise HTTPException(404)
    if campaign is not None:
        role = await current(owner, campaign)
        if role not in ('gm', 'player'):
            raise HTTPException(404)
        owner['campaigns'][campaign] = role
    # The Hub result may have changed during the owner lookup.
    if await current(principal, None) != 'active':
        raise HTTPException(403)
    if campaign is not None and await current(principal, campaign) != 'gm':
        raise HTTPException(403)
    return owner


async def submit_character_portrait(body, principal, queue):
    if body.image.type != 'portrait' or body.image.grid is not None:
        raise HTTPException(422)
    owner = await character_portrait_owner(body, principal, queue, generate=True)
    policy = queue.image_policy(body.campaign_ref)
    model = (policy.image_model if policy else None) or getattr(queue.providers, 'default_image_model', None)
    if model is None:
        raise JobError('provider_unavailable')
    provider = await queue.approved_image_provider(model, verify_free=True)
    if provider.cost_upper_bound(body.image) != 0:
        raise JobError('cost_not_free')
    # submit repeats the live owner check and applies its normal quota and zero-budget limits.
    generation = Generation(image=body.image, provider='openrouter-image', model=model,
                            campaign_ref=body.campaign_ref)
    delegation = {'sub': 'service/characters', 'token_use': 'service',
                  'campaigns': {body.campaign_ref:'gm'} if body.campaign_ref else {}}
    return await queue.submit(generation, owner, delegator=delegation)


async def character_portrait_job(ident, body, principal, queue):
    owner = await character_portrait_owner(body, principal, queue)
    with Session(queue.store.engine) as session:
        job = session.get(Job, 'job/' + str(UUID(str(ident))))
        if (job is None or job.owner_sub != owner['sub'] or job.campaign_ref != body.campaign_ref
                or job.request.get('kind') != 'image' or job.request.get('image', {}).get('type') != 'portrait'):
            raise HTTPException(404)
        return job


async def verify_character_portrait(ident, body, principal, queue):
    # Scope/audience are checked by the route's existing read_principal dependency.
    if principal.get('token_use') != 'service' or principal.get('sub') != 'service/characters':
        raise HTTPException(403)
    current = queue.visibility.current
    if await current(principal, None) != 'active':
        raise HTTPException(403)
    campaign = body.campaign_ref
    if campaign is not None:
        claimed = principal.get('campaigns', {}).get(campaign)
        if claimed != 'gm' or await current(principal, campaign) != claimed:
            raise HTTPException(403)
    # This target comes from the authorized character record in the trusted service.
    owner = {'sub': body.owner_sub, 'token_use': 'user', 'campaigns': {}}
    if await current(owner, None) != 'active':
        raise HTTPException(404)
    if campaign is not None and await current(owner, campaign) not in ('gm', 'player'):
        raise HTTPException(404)
    # Owner checks await the Hub: refresh the caller again before issuing proof.
    if await current(principal, None) != 'active':
        raise HTTPException(403)
    if campaign is not None and await current(principal, campaign) != 'gm':
        raise HTTPException(403)
    asset_id = 'asset/' + str(UUID(str(ident)))
    with Session(queue.store.engine) as session:
        asset = session.get(Asset, asset_id)
        if (asset is None or asset.owner_sub != body.owner_sub or asset.campaign_ref != campaign
                or asset.type != 'portrait' or not asset.mime.startswith('image/')):
            raise HTTPException(404)
        jobs = session.exec(select(Job).where(
            Job.request_fingerprint == asset.request_fingerprint,
            Job.owner_sub == asset.owner_sub,
            Job.campaign_ref == asset.campaign_ref,
            Job.status == 'done'))
        if not any(asset.id in job.asset_ids for job in jobs):
            raise HTTPException(404)
    return {'asset_ref': 'media:' + asset_id, 'valid': True}


async def verify_character_revealed_portrait(ident, body, principal, queue):
    """Authorize a campaign member to read an explicitly revealed portrait.

    This is a visibility proof, not an ownership proof: the asset owner is
    deliberately irrelevant. Characters supplies a viewer already authorized
    for its public projection; Media checks that claim against the live Hub.
    """
    if principal.get('token_use') != 'service' or principal.get('sub') != 'service/characters':
        raise HTTPException(403)
    current = queue.visibility.current
    campaign = body.campaign_ref
    if (principal.get('campaigns', {}).get(campaign) != 'gm'
            or await current(principal, None) != 'active'
            or await current(principal, campaign) != 'gm'):
        raise HTTPException(403)
    viewer = {'sub': body.viewer_sub, 'token_use': 'user', 'campaigns': {}}
    if (await current(viewer, None) != 'active'
            or await current(viewer, campaign) not in ('player', 'gm')):
        raise HTTPException(403)
    # The viewer lookup awaits the Hub; the caller can have been revoked meanwhile.
    if await current(principal, None) != 'active' or await current(principal, campaign) != 'gm':
        raise HTTPException(403)
    asset_id = 'asset/' + str(UUID(str(ident)))
    with Session(queue.store.engine) as session:
        asset = session.get(Asset, asset_id)
        if (asset is None or asset.type != 'portrait' or asset.campaign_ref != campaign
                or not asset.revealed or asset.mime not in ('image/png', 'image/jpeg')):
            raise HTTPException(404)
        return asset
