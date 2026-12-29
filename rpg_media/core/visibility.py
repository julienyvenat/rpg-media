"""Campaign publication with fresh authority and durable idempotent receipts."""
import asyncio
from copy import deepcopy
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from sqlmodel import Session

from rpg_kit.identity import require_scope
from .observability import LOGGER
from .jobs import JobError
from .membership import CampaignNotAllocated
from .models import Asset, VisibilityReceipt
from .storage import may_read


# Vérifications simultanées auprès du hub pour une lecture : assez pour un compte de 100 campagnes, sans l'inonder.
MEMBERSHIP_CHECKS = 8


class VisibilityChange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revealed: StrictBool
    operation_id: UUID
    expected_version: StrictInt = Field(ge=1)


class AssetVisibility:
    def __init__(self, store, queue):
        self.store, self.queue = store, queue

    async def current(self, principal, campaign):
        try:
            return await self.queue.membership(principal, campaign)
        except JobError:
            raise
        except Exception:
            raise JobError('hub_unavailable') from None

    async def read_actor(self, principal, only=None):
        """Refresh campaign claims before filtering, counting and pagination.

        With ``only``, refresh just those campaigns: the actor keeps no other campaign, so it can only lose access."""
        result = deepcopy(principal)
        claims = [(campaign, role) for campaign, role in principal.get('campaigns', {}).items()
                  if only is None or campaign in only]
        turns = asyncio.Semaphore(MEMBERSHIP_CHECKS)

        async def check(campaign):
            async with turns:
                try:
                    return await self.current(principal, campaign)
                except CampaignNotAllocated:
                    # Explicit hub 403: media is not allocated on this campaign. No access through it; never a grant.
                    # One warning per campaign per call (dict keys are unique); campaign id only, no user data or token.
                    LOGGER.warning('campaign_not_allocated', extra={'event': 'campaign_not_allocated', 'campaign': str(campaign)[:128]})
                    return None

        checks = [asyncio.ensure_future(check(campaign)) for campaign, _ in claims]
        try:
            roles = await asyncio.gather(*checks)
        except BaseException:
            # Any other hub failure refuses the whole read, as before; the remaining checks are dropped.
            for task in checks:
                task.cancel()
            await asyncio.gather(*checks, return_exceptions=True)
            raise
        result['campaigns'] = {campaign: claimed for (campaign, claimed), current in zip(claims, roles)
                               if current is not None and current == claimed}
        return result

    async def get(self, ident, principal):
        # Claims first: refreshing only narrows them, so an asset they do not open stays 404 without asking the hub.
        asset = self.store.get(ident, principal)
        if asset is None:
            raise HTTPException(404)
        # Then the asset's own campaign only (YVE-512): one hub check per read, whatever the token carries.
        actor = await self.read_actor(principal, {asset.campaign_ref})
        if not may_read(asset, actor):
            raise HTTPException(404)
        return asset

    async def change(self, ident, body, principal, *, authorize=None):
        try:
            require_scope(principal, 'media:generate')
        except PermissionError:
            raise HTTPException(403) from None
        asset_id = 'asset/' + str(UUID(str(ident)))
        with Session(self.store.engine) as session:
            asset = session.get(Asset, asset_id)
            if asset is None or asset.campaign_ref is None:
                raise HTTPException(404)
            campaign = asset.campaign_ref
        claimed = principal.get('campaigns', {}).get(campaign)
        if claimed not in ('gm', 'player'):
            raise HTTPException(404)
        current = await self.current(principal, campaign)
        if current != claimed:
            raise HTTPException(404)
        if claimed != 'gm':
            raise HTTPException(403)
        if authorize is not None: await authorize()
        request = body.model_dump(mode='json')
        operation = str(body.operation_id)
        # SQLite serialization makes version check, receipt and publication indivisible.
        with Session(self.store.engine) as session:
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            receipt = session.get(VisibilityReceipt, (principal['sub'], operation))
            if receipt:
                if receipt.asset_id != asset_id or receipt.request != request:
                    raise HTTPException(409)
                return deepcopy(receipt.result)
            asset = session.get(Asset, asset_id)
            if asset is None or asset.campaign_ref != campaign:
                raise HTTPException(404)
            if asset.visibility_version != body.expected_version:
                raise HTTPException(409)
            asset.revealed = body.revealed
            asset.visibility_version += 1
            result = {'asset_ref': 'media:' + asset_id, 'revealed': asset.revealed,
                      'visibility_version': asset.visibility_version, 'operation_id': operation}
            session.add(asset)
            session.add(VisibilityReceipt(actor_sub=principal['sub'], operation_id=operation,
                asset_id=asset_id, request=request, result=result))
            session.commit()
            return result
