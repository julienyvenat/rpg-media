"""Narrow server-to-server portrait ownership proof, independent of visibility."""
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from sqlmodel import Session, select

from .models import Asset, Job


class CharacterPortraitCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    owner_sub: StrictStr = Field(max_length=128, pattern=r'^user/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
    campaign_ref: StrictStr | None = Field(..., max_length=128, pattern=r'^campaign/[a-z0-9]+(?:[_-][a-z0-9]+)*$')


class CharacterPortraitProof(BaseModel):
    asset_ref: str
    valid: bool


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
