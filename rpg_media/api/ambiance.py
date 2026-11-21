"""Routes REST d'ambiance de session (scènes, visuel, sons, narration d'ouverture).

État en mémoire du processus, par campagne : perdu au redémarrage (voir docs/ambiance.md).
Lecture : membre de la campagne (``media:read``) ; écriture et ouverture : MJ (``media:generate``).
"""
from __future__ import annotations

from typing import Literal

from fastapi import Depends, Response
from pydantic import BaseModel, ConfigDict, Field

from rpg_media.core.ambiance import AmbianceBoard, AmbianceError, Scene
from rpg_media.core.auth import generate_principal, read_principal
from rpg_media.core.jobs import JobError
from .media import campaign_reference


class SceneInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    opening: str = Field(min_length=1, max_length=4096)
    visuals: list[str] = Field(default_factory=list, max_length=20)
    sound: str | None = Field(default=None, max_length=64)


class VisualInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1, max_length=200)


class OpenInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(default="fake-speech", min_length=1, max_length=100)
    lang: Literal["en", "fr"] = "fr"


def scene_view(board: AmbianceBoard, scene: Scene):
    return {"id": scene.id, "name": scene.name, "opening": scene.opening, "visuals": list(scene.visuals),
            "visual": scene.visual, "sound": scene.sound, "sound_url": board.sound_url(scene.id), "opened": scene.opened}


def register_ambiance(app, queue, presets):
    boards: dict[str, AmbianceBoard] = {}
    app.state.ambiance = boards

    def board(campaign):
        if campaign not in boards:
            boards[campaign] = AmbianceBoard(presets)
        return boards[campaign]

    async def member(campaign, principal, *, gm=False):
        role = await queue.authorize(principal, campaign, submitting=gm)
        if gm and role != "gm":
            raise JobError("forbidden")
        return role

    @app.get("/api/v1/campaigns/{campaign_id}/ambiance/sounds")
    async def sounds(campaign_id: str, response: Response, principal=Depends(read_principal)):
        campaign = campaign_reference(campaign_id)
        await member(campaign, principal)
        response.headers["Cache-Control"] = "no-store"
        return {"items": [{"id": p.id, "url": p.url} for p in sorted(presets.values(), key=lambda p: p.id)]}

    @app.get("/api/v1/campaigns/{campaign_id}/ambiance/scenes")
    async def scenes(campaign_id: str, response: Response, principal=Depends(read_principal)):
        campaign = campaign_reference(campaign_id)
        role = await member(campaign, principal)
        value = board(campaign)
        response.headers["Cache-Control"] = "no-store"
        # Filtrage côté serveur : hors MJ, seules les scènes ouvertes sont renvoyées (champs et identifiants).
        return {"items": [scene_view(value, s) for s in value.scenes.values() if role == "gm" or s.opened]}

    @app.get("/api/v1/campaigns/{campaign_id}/ambiance/scenes/{scene_id}")
    async def get_scene(campaign_id: str, scene_id: str, response: Response, principal=Depends(read_principal)):
        campaign = campaign_reference(campaign_id)
        role = await member(campaign, principal)
        value = board(campaign)
        response.headers["Cache-Control"] = "no-store"
        found = value.scene(scene_id)
        if role != "gm" and not found.opened:
            raise AmbianceError("scene_not_found")  # même réponse qu'une scène absente : pas de fuite d'existence
        return scene_view(value, found)

    @app.put("/api/v1/campaigns/{campaign_id}/ambiance/scenes/{scene_id}", status_code=201)
    async def put_scene(campaign_id: str, scene_id: str, body: SceneInput, response: Response,
                        principal=Depends(generate_principal)):
        campaign = campaign_reference(campaign_id)
        await member(campaign, principal, gm=True)
        value = board(campaign)
        response.headers["Cache-Control"] = "no-store"
        return scene_view(value, value.add_scene(scene_id, body.name, body.opening,
                                                 visuals=tuple(body.visuals), sound=body.sound))

    @app.put("/api/v1/campaigns/{campaign_id}/ambiance/scenes/{scene_id}/visual")
    async def put_visual(campaign_id: str, scene_id: str, body: VisualInput, response: Response,
                         principal=Depends(generate_principal)):
        campaign = campaign_reference(campaign_id)
        await member(campaign, principal, gm=True)
        value = board(campaign)
        response.headers["Cache-Control"] = "no-store"
        return scene_view(value, value.select_visual(scene_id, body.asset_id))

    @app.post("/api/v1/campaigns/{campaign_id}/ambiance/scenes/{scene_id}/open", status_code=202)
    async def open_scene(campaign_id: str, scene_id: str, body: OpenInput, response: Response,
                         principal=Depends(generate_principal)):
        campaign = campaign_reference(campaign_id)
        await member(campaign, principal, gm=True)
        response.headers["Cache-Control"] = "no-store"
        return await board(campaign).open_scene(queue, principal, scene_id, campaign_ref=campaign,
                                                provider=body.provider, lang=body.lang)
