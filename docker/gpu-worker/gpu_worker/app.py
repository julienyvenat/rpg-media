"""Local GPU server for rpg-media (CDC identité des PNJ, lot 1), run on the dedicated GTX 1080 PC.

One job at a time: every model chosen at the bench (docs/banc-gtx1080 in rpg-platform) fills most of the 8 GB card.
Contract: docs/local-gpu.md in rpg-media. No authentication: reachable only on the private network.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import threading
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

LOG = logging.getLogger("gpu_worker")
SIZES = {(1024, 1024), (1536, 1024), (1024, 1536)}
MAX_REFERENCE_BYTES = 10 * 1024 * 1024
MAX_MAP_BYTES = 16 * 1024 * 1024


class SpeechBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["design", "clone"]
    text: str = Field(min_length=1, max_length=1000)
    lang: Literal["fr", "en"] = "fr"
    seed: int = Field(default=0, ge=0, le=2**31 - 1)
    voice_design: str | None = Field(default=None, min_length=1, max_length=1000)
    reference_audio: str | None = Field(default=None, max_length=MAX_REFERENCE_BYTES * 4 // 3 + 4)
    reference_text: str | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def voice_source(self):
        if self.mode == "design" and (self.voice_design is None or self.reference_audio is not None):
            raise ValueError("design needs voice_design only")
        if self.mode == "clone" and (self.reference_audio is None or self.reference_text is None or self.voice_design):
            raise ValueError("clone needs reference_audio and reference_text")
        return self


class ImageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=10000)
    width: int
    height: int
    seed: int = Field(default=0, ge=0, le=2**31 - 1)

    @model_validator(mode="after")
    def known_size(self):
        if (self.width, self.height) not in SIZES:
            raise ValueError("unsupported size")
        return self


class MusicBody(BaseModel):
    """Morceau instrumental en boucle (CDC Musique générée en local, lot 1) ; durée fixée par le serveur (MG-8).
    Avec `lyrics` et `vocal_language` : chanson chantée, sans boucle (lot 5, paroles déjà validées par rpg-media)."""
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=2000)
    seed: int = Field(default=0, ge=0, le=2**31 - 1)
    bpm: int | None = Field(default=None, ge=40, le=220)
    lyrics: str | None = Field(default=None, min_length=1, max_length=4000)
    vocal_language: Literal["fr", "en"] | None = None

    @model_validator(mode="after")
    def song_has_its_language(self):
        if (self.lyrics is None) != (self.vocal_language is None):
            raise ValueError("lyrics and vocal_language go together")
        return self


class LoopNotFound(Exception):
    """Aucun point de coupe ne donne une boucle sans coupure, même avec une autre graine (MG-8)."""


class WallsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str = Field(min_length=4, max_length=MAX_MAP_BYTES * 4 // 3 + 4)


class CutoutBody(WallsBody):
    """Portrait PNG à détourer (jeton de la battlemap, CDC identité des PNJ ID-12)."""


def gpu_memory() -> tuple[int | None, int | None]:
    """Mémoire de la carte (utilisée, totale) en octets pour la page santé de rpg-media ; sans charger de modèle.
    (None, None) sans torch ou sans CUDA."""
    try:
        import torch
        if not torch.cuda.is_available():
            return None, None
        free, total = torch.cuda.mem_get_info()
        return int(total - free), int(total)
    except Exception:
        return None, None


def create_app(backend) -> FastAPI:
    """`backend` provides models(), design(), clone() returning WAV bytes, image() returning PNG bytes, walls()
    returning raw line segments of a map image, cutout() returning a transparent PNG and music() returning a WAV loop
    with its measures (blocking)."""
    app = FastAPI(title="rpg-media GPU worker", docs_url=None, redoc_url=None, openapi_url=None)
    # Taken inside the worker thread: a cancelled request (client gone) keeps the card until its generation ends.
    lock = threading.Lock()

    def locked(function, *args):
        with lock:
            return function(*args)

    async def exclusive(function, *args):
        # A single queue: the card never holds two models, and requests wait their turn.
        try:
            return await asyncio.to_thread(locked, function, *args)
        except LoopNotFound:
            raise HTTPException(409, "loop_not_found") from None
        except Exception:
            LOG.exception("generation failed")  # never the text or prompt: they can be GM-only
            raise HTTPException(500, "generation_failed") from None

    # rembg runs on the CPU: a cutout never waits for a voice or an image holding the card, one cutout at a time.
    cutout_lock = threading.Lock()

    def cut(picture):
        with cutout_lock:
            return backend.cutout(picture)

    def decoded_png(body):
        try:
            picture = base64.b64decode(body.image, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(422, "invalid_image") from None
        if not picture.startswith(b"\x89PNG") or len(picture) > MAX_MAP_BYTES:
            raise HTTPException(422, "invalid_image")
        return picture

    @app.get("/health")
    async def health():
        used, total = gpu_memory()
        return {"status": "ok", "busy": lock.locked(), "models": backend.models(),
                "memory_used_bytes": used, "memory_total_bytes": total}

    @app.post("/speech")
    async def speech(body: SpeechBody):
        if body.mode == "design":
            audio = await exclusive(backend.design, body.text, body.lang, body.voice_design, body.seed)
        else:
            try:
                reference = base64.b64decode(body.reference_audio, validate=True)
            except (binascii.Error, ValueError):
                raise HTTPException(422, "invalid_reference") from None
            if not reference.startswith(b"RIFF") or len(reference) > MAX_REFERENCE_BYTES:
                raise HTTPException(422, "invalid_reference")
            audio = await exclusive(backend.clone, body.text, body.lang, reference, body.reference_text, body.seed)
        return Response(audio, media_type="audio/wav")

    @app.post("/image")
    async def image(body: ImageBody):
        picture = await exclusive(backend.image, body.prompt, body.width, body.height, body.seed)
        return Response(picture, media_type="image/png")

    @app.post("/music")
    async def music(body: MusicBody):
        # Même file que la voix et l'image : le moteur décharge leur modèle, puis la musique tourne dans un autre
        # processus, qui rend la carte en se terminant.
        if body.lyrics is not None:
            audio, measures = await exclusive(backend.music, body.prompt, body.bpm, body.seed, body.lyrics,
                                              body.vocal_language)
            return Response(audio, media_type="audio/wav", headers={
                "X-Music-Seed": str(measures["seed"]), "X-Song-Seconds": f"{measures['duration_s']:.3f}",
                "X-Song-Start": f"{measures['start_s']:.3f}"})
        audio, measures = await exclusive(backend.music, body.prompt, body.bpm, body.seed)
        headers = {"X-Music-Seed": str(measures["seed"])}
        headers.update({"X-Loop-" + name: f"{measures[key]:.3f}" for name, key in (
            ("Seconds", "duration_s"), ("Start", "start_s"), ("Cut", "cut_s"), ("Jump-Db", "jump_db"),
            ("Similarity", "similarity"))})
        return Response(audio, media_type="audio/wav", headers=headers)

    @app.post("/walls")
    async def walls(body: WallsBody):
        return {"lines": await exclusive(backend.walls, decoded_png(body))}

    @app.post("/cutout")
    async def cutout(body: CutoutBody):
        picture = decoded_png(body)
        try:
            result = await asyncio.to_thread(cut, picture)
        except Exception:
            LOG.exception("cutout failed")
            raise HTTPException(500, "generation_failed") from None
        return Response(result, media_type="image/png")

    return app
