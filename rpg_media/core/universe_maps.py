"""Cartes d'univers générées pour le codex (CDC « Créer un univers par chat », lot 6, UC-19).

Même schéma que les portraits délégués par rpg-characters : seul ``service/codex`` appelle ces routes, pour un membre
(``owner_sub``) qu'il a lui-même autorisé à écrire dans l'univers ; le job et l'image appartiennent à ce membre, hors de
toute campagne. rpg-media vérifie en direct auprès du hub que le service et le membre sont actifs, puis applique les
quotas, le budget nul et le modèle gratuit approuvé, comme pour toute génération."""
import asyncio
import base64
import binascii
from uuid import UUID

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from sqlmodel import Session

from .models import Asset, Job
from .jobs import Generation, JobError
from .wall_detection import DetectionError, prepare, propose_walls
from rpg_media.providers.images import ImageRequest, ProviderError

CODEX = 'service/codex'
UNIVERSE_REF = r'^codex:universe/[a-z0-9]+(?:[_-][a-z0-9]+)*$'


class UniverseMapCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    owner_sub: StrictStr = Field(max_length=128, pattern=r'^user/[a-z0-9]+(?:[_-][a-z0-9]+)*$')
    universe_ref: StrictStr = Field(max_length=300, pattern=UNIVERSE_REF)


class UniverseMapGeneration(UniverseMapCheck):
    image: ImageRequest
    style_id: StrictStr | None = Field(default='style/world-map', max_length=200)


class UniverseWallDetection(UniverseMapCheck):
    """Image de la carte du codex (16 Mio au plus, comme ses cartes), en base64."""
    image_base64: StrictStr = Field(min_length=4, max_length=16 * 1024 * 1024 * 4 // 3 + 4)


async def universe_map_owner(body, principal, queue, *, generate=False):
    if principal.get('token_use') != 'service' or principal.get('sub') != CODEX:
        raise HTTPException(403)
    if generate and 'media:generate' not in principal.get('scope', []):
        raise HTTPException(403)
    current = queue.visibility.current
    if await current(principal, None) != 'active':
        raise HTTPException(403)
    owner = {'sub': body.owner_sub, 'token_use': 'user', 'campaigns': {}, 'scope': ['media:generate', 'media:read']}
    if await current(owner, None) != 'active':
        raise HTTPException(404)
    # The owner lookup awaited the Hub: the service may have been revoked meanwhile.
    if await current(principal, None) != 'active':
        raise HTTPException(403)
    return owner


async def submit_universe_map(body, principal, queue):
    if body.image.type != 'map' or body.image.grid is not None:
        raise HTTPException(422)
    owner = await universe_map_owner(body, principal, queue, generate=True)
    model = getattr(queue.providers, 'default_image_model', None)
    if model is None:
        raise JobError('provider_unavailable')
    provider = await queue.approved_image_provider(model, verify_free=True)
    if provider.cost_upper_bound(body.image) != 0:
        raise JobError('cost_not_free')
    generation = Generation(image=body.image, provider='openrouter-image', model=model, universe_ref=body.universe_ref,
                            style_id=body.style_id)
    return await queue.submit(generation, owner, delegator={'sub': CODEX, 'token_use': 'service', 'campaigns': {}})


def _job(session, ident, body):
    job = session.get(Job, 'job/' + str(UUID(str(ident))))
    if (job is None or job.owner_sub != body.owner_sub or job.campaign_ref is not None
            or job.request.get('kind') != 'image' or job.request.get('image', {}).get('type') != 'map'
            or job.request.get('universe_ref') != body.universe_ref):
        raise HTTPException(404)
    return job


async def universe_map_job(ident, body, principal, queue):
    await universe_map_owner(body, principal, queue)
    with Session(queue.store.engine) as session:
        return _job(session, ident, body)


async def universe_map_asset(ident, job_ident, body, principal, queue):
    """Image produite par un job de carte de ce membre et de cet univers, et par lui seul."""
    await universe_map_owner(body, principal, queue)
    with Session(queue.store.engine) as session:
        job = _job(session, job_ident, body)
        asset_id = 'asset/' + str(UUID(str(ident)))
        asset = session.get(Asset, asset_id)
        if (job.status != 'done' or asset_id not in job.asset_ids or asset is None or asset.type != 'map'
                or asset.owner_sub != body.owner_sub or asset.campaign_ref is not None
                or asset.universe_ref != body.universe_ref or asset.mime not in ('image/png', 'image/jpeg')):
            raise HTTPException(404)
        return asset


# Une détection à la fois : l'image décodée et le tri tiennent en mémoire du NAS, et le PC n'en traite qu'une.
_DETECTING = asyncio.Lock()


async def detect_universe_walls(body, principal, queue, detector):
    """Murs et portes proposés sur une carte du codex (CDC Murs, lot 2, MV-2) : rien n'est enregistré, ni ici ni au codex.

    Seul le PC de calcul local détecte (coût nul, à la demande) ; absent, éteint, périmé ou occupé, la demande échoue
    proprement (503) avant de décoder l'image."""
    await universe_map_owner(body, principal, queue, generate=True)
    try:
        image = base64.b64decode(body.image_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422) from None
    if detector is None:
        raise JobError('provider_unavailable')
    if _DETECTING.locked():
        raise JobError('provider_busy')
    async with _DETECTING:
        state = await detector.state()
        if state != 'ready':
            raise JobError({'busy': 'provider_busy', 'outdated': 'provider_outdated'}.get(state, 'provider_unavailable'))
        try:
            analysed, width, height = await run_in_threadpool(prepare, image)
        except DetectionError as error:
            raise JobError(str(error)) from None
        try:
            lines = await detector.lines(analysed)
        except ProviderError as error:
            # Réponse trop grosse ou mal formée : panne du PC, pas une erreur de la demande.
            raise JobError('provider_unavailable' if error.code == 'provider_unavailable' else 'provider_failed') from None
        proposal = await run_in_threadpool(propose_walls, analysed, lines)
    return {**proposal, 'width': width, 'height': height, 'provider': detector.name, 'model': detector.model}
