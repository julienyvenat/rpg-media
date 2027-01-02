"""Narrow server-to-server portrait ownership proof, independent of visibility."""
import asyncio
from typing import Annotated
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


CharacterAssetRef = Annotated[StrictStr, Field(
    max_length=48, pattern=r'^media:asset/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')]


class CharacterRevealedPortraitEntry(BaseModel):
    model_config = ConfigDict(extra='forbid')
    asset_ref: CharacterAssetRef
    campaign_ref: StrictStr = Field(max_length=128, pattern=r'^campaign/[a-z0-9]+(?:[_-][a-z0-9]+)*$')


class CharacterRevealedPortraitBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    viewer_sub: StrictStr = Field(max_length=128, pattern=r'^user/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
    entries: list[CharacterRevealedPortraitEntry] = Field(min_length=1, max_length=200)


class CharacterRevealedPortraitBatchProof(BaseModel):
    revealed_asset_refs: list[str]


UNIVERSE_REF = r'^codex:universe/[a-z0-9]+(?:[_-][a-z0-9]+)*$'


class CharacterPortraitGeneration(CharacterPortraitCheck):
    image: ImageRequest
    # Direction artistique par univers, lot 5 (DAU-6) : l'univers de la fiche du personnage, que characters a vérifié
    # lié à sa campagne. La fiche de l'univers s'applique alors comme aux autres images de campagne.
    universe_ref: StrictStr | None = Field(default=None, max_length=128, pattern=UNIVERSE_REF)


class CharacterPortraitRestyle(CharacterPortraitCheck):
    """Lot 5 (DAU-16) : refaire un portrait existant au style courant de l'univers, pour le proposer au joueur."""
    campaign_ref: StrictStr = Field(max_length=128, pattern=r'^campaign/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
    universe_ref: StrictStr = Field(max_length=128, pattern=UNIVERSE_REF)
    asset_ref: CharacterAssetRef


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


async def submit_character_portrait(body, principal, queue, *, priority='normal'):
    if body.image.type != 'portrait' or body.image.grid is not None:
        raise HTTPException(422)
    if body.universe_ref is not None and body.campaign_ref is None:
        # Characters ne rattache un univers qu'à un personnage de campagne ; hors campagne, aucun lien n'est prouvé (§7).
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
                            campaign_ref=body.campaign_ref, universe_ref=body.universe_ref, priority=priority)
    delegation = {'sub': 'service/characters', 'token_use': 'service',
                  'campaigns': {body.campaign_ref:'gm'} if body.campaign_ref else {}}
    return await queue.submit(generation, owner, delegator=delegation)


async def restyle_character_portrait(body, principal, queue):
    """Le même portrait, à la fiche courante de l'univers, en priorité `background` ; le prompt n'est jamais rendu."""
    await character_portrait_owner(body, principal, queue, generate=True)
    asset_id = body.asset_ref.removeprefix('media:')
    with Session(queue.store.engine) as session:
        asset = session.get(Asset, asset_id)
        if (asset is None or asset.owner_sub != body.owner_sub or asset.campaign_ref != body.campaign_ref
                or asset.type != 'portrait' or asset.mime not in ('image/png', 'image/jpeg')):
            raise HTTPException(404)
        jobs = session.exec(select(Job).where(
            Job.request_fingerprint == asset.request_fingerprint, Job.owner_sub == asset.owner_sub,
            Job.campaign_ref == asset.campaign_ref, Job.status == 'done')).all()
        source = next((job.request for job in jobs if asset.id in job.asset_ids), None)
    # La demande d'origine, avant la charte ou la fiche qui l'ont habillée (Asset.prompt est la consigne finale).
    image = (source or {}).get('image') or {}
    prompt = (source or {}).get('input_prompt')
    if source is None or source.get('kind') != 'image' or not isinstance(prompt, str) or not prompt:
        raise HTTPException(404)
    if await queue.art_directions(body.universe_ref, body.campaign_ref) is None:
        # Sans fiche lisible, le portrait refait serait sous la charte : rien de nouveau à proposer au joueur.
        raise JobError('art_direction_unavailable')
    request = ImageRequest(type='portrait', prompt=prompt, width=image.get('width', 1024),
                           height=image.get('height', 1024), lang=image.get('lang', 'en'))
    generation = CharacterPortraitGeneration(owner_sub=body.owner_sub, campaign_ref=body.campaign_ref,
                                             universe_ref=body.universe_ref, image=request)
    return await submit_character_portrait(generation, principal, queue, priority='background')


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


async def authorize_character_revealed_viewer(body, principal, queue):
    """Refresh service and viewer membership once for a projection request."""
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


async def verify_character_revealed_portrait(ident, body, principal, queue):
    """Authorize a campaign member to read an explicitly revealed portrait.

    This is a visibility proof, not an ownership proof: the asset owner is
    deliberately irrelevant. Characters supplies a viewer already authorized
    for its public projection; Media checks that claim against the live Hub.
    """
    await authorize_character_revealed_viewer(body, principal, queue)
    campaign = body.campaign_ref
    asset_id = 'asset/' + str(UUID(str(ident)))
    with Session(queue.store.engine) as session:
        asset = session.get(Asset, asset_id)
        if (asset is None or asset.type != 'portrait' or asset.campaign_ref != campaign
                or not asset.revealed or asset.mime not in ('image/png', 'image/jpeg')):
            raise HTTPException(404)
        return asset


async def character_revealed_portraits_status(body, principal, queue):
    if principal.get('token_use') != 'service' or principal.get('sub') != 'service/characters':
        raise HTTPException(403)
    campaigns = set(entry.campaign_ref for entry in body.entries)
    if any(principal.get('campaigns', {}).get(campaign) != 'gm' for campaign in campaigns):
        raise HTTPException(403)
    current = queue.visibility.current
    if await current(principal, None) != 'active':
        raise HTTPException(403)
    if any(role != 'gm' for role in await asyncio.gather(
            *(current(principal, campaign) for campaign in campaigns))):
        raise HTTPException(403)
    viewer = {'sub': body.viewer_sub, 'token_use': 'user', 'campaigns': {}}
    if await current(viewer, None) != 'active':
        raise HTTPException(403)
    if any(role not in ('player', 'gm') for role in await asyncio.gather(
            *(current(viewer, campaign) for campaign in campaigns))):
        raise HTTPException(403)
    if await current(principal, None) != 'active':
        raise HTTPException(403)
    if any(role != 'gm' for role in await asyncio.gather(
            *(current(principal, campaign) for campaign in campaigns))):
        raise HTTPException(403)
    ids = list(dict.fromkeys(entry.asset_ref.removeprefix('media:') for entry in body.entries))
    with Session(queue.store.engine) as session:
        matches = session.exec(select(Asset).where(
            Asset.id.in_(ids), Asset.type == 'portrait', Asset.revealed == True,
            Asset.mime.in_(('image/png', 'image/jpeg')))).all()
    found = {asset.id: asset.campaign_ref for asset in matches}
    result = list(dict.fromkeys(entry.asset_ref for entry in body.entries
        if found.get(entry.asset_ref.removeprefix('media:')) == entry.campaign_ref))
    return {'revealed_asset_refs': result}
