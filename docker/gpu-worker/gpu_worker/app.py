"""Local GPU server for rpg-media (CDC identité des PNJ, lot 1), run on the dedicated GTX 1080 PC.

One job at a time: every model chosen at the bench (docs/banc-gtx1080 in rpg-platform) fills most of the 8 GB card.
Live transcription (CDC Saisie vocale, lot 1) waits for the card ahead of every other request, for a bounded time.
Contract: docs/local-gpu.md in rpg-media. No authentication: reachable only on the private network.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from contextlib import asynccontextmanager
import heapq
import itertools
import logging
import threading
import time
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

LOG = logging.getLogger("gpu_worker")
SIZES = {(1024, 1024), (1536, 1024), (1024, 1536)}
MAX_REFERENCE_BYTES = 10 * 1024 * 1024
MAX_MAP_BYTES = 16 * 1024 * 1024
MAX_AUDIO_BYTES = 2 * 1024 * 1024
MAX_AUDIO_SECONDS = 30.0
MAX_SESSION_SECONDS = 90.0  # un morceau d'enregistrement de séance (la table en envoie un par minute)
LIVE, QUEUED = 0, 1  # priorités de la carte : transcription en direct (SV-10), puis tout le reste dans l'ordre


class SpeechBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["design", "clone"]
    text: str = Field(min_length=1, max_length=1000)
    lang: Literal["fr", "en"] = "fr"
    seed: int = Field(default=0, ge=0, le=2**31 - 1)
    voice_design: str | None = Field(default=None, min_length=1, max_length=1000)
    reference_audio: str | None = Field(default=None, max_length=MAX_REFERENCE_BYTES * 4 // 3 + 4)
    reference_text: str | None = Field(default=None, min_length=1, max_length=2000)
    emotion: Literal["fear", "anger", "threat"] | None = None  # réplique fétiche clonée, dite avec son émotion

    @model_validator(mode="after")
    def voice_source(self):
        if self.mode == "design" and (self.voice_design is None or self.reference_audio is not None or self.emotion):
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


class AnimateBody(BaseModel):
    """Portrait PNG ou JPEG à animer pendant la durée d'une réplique (CDC identité des PNJ ID-14)."""
    model_config = ConfigDict(extra="forbid")
    image: str = Field(min_length=4, max_length=MAX_MAP_BYTES * 4 // 3 + 4)
    seconds: float = Field(gt=0, le=60)


class TranscribeBody(BaseModel):
    """Phrase dictée (WebM/Opus, Ogg, MP4/AAC ou WAV, déjà vérifiée par rpg-media) ; `vocabulary` ne contient que les
    noms connus du joueur (SV-8) ; `budget_s` est le temps laissé au serveur pour répondre : au-delà, « saturated »
    tout de suite plutôt qu'un calcul que l'appelant n'attendra plus (SV-11)."""
    model_config = ConfigDict(extra="forbid")
    audio: str = Field(min_length=4, max_length=MAX_AUDIO_BYTES * 4 // 3 + 4)
    lang: Literal["fr", "en"] = "fr"
    vocabulary: list[str] = Field(default_factory=list, max_length=100)
    budget_s: float = Field(default=3.5, gt=0, le=10)

    @model_validator(mode="after")
    def short_names(self):
        if any(not 0 < len(name) <= 80 for name in self.vocabulary):
            raise ValueError("vocabulary names are 1 to 80 characters")
        return self


class SessionBody(BaseModel):
    """Morceau d'un micro de la séance, transcrit après la partie (lot 5, SV-12) : pas de délai, la carte est prise
    comme pour une image, derrière toute phrase en direct (SV-15)."""
    model_config = ConfigDict(extra="forbid")
    audio: str = Field(min_length=4, max_length=MAX_AUDIO_BYTES * 4 // 3 + 4)
    lang: Literal["fr", "en"] = "fr"
    vocabulary: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def short_names(self):
        if any(not 0 < len(name) <= 80 for name in self.vocabulary):
            raise ValueError("vocabulary names are 1 to 80 characters")
        return self


class PriorityLock:
    """Verrou de la carte : une transcription en direct (LIVE) passe devant toute voix, image, détection ou musique
    en attente (QUEUED), sans interrompre le calcul en cours ; ordre d'arrivée à priorité égale."""

    def __init__(self):
        self._condition = threading.Condition()
        self._held = False
        self._waiting: list[tuple[int, int]] = []
        self._tickets = itertools.count()

    def acquire(self, priority=QUEUED, timeout=None) -> bool:
        with self._condition:
            ticket = (priority, next(self._tickets))
            heapq.heappush(self._waiting, ticket)
            deadline = None if timeout is None else time.monotonic() + timeout
            while self._held or self._waiting[0] != ticket:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    self._waiting.remove(ticket)
                    heapq.heapify(self._waiting)
                    self._condition.notify_all()  # le suivant était peut-être derrière ce ticket
                    return False
                self._condition.wait(remaining)
            heapq.heappop(self._waiting)
            self._held = True
            return True

    def release(self):
        with self._condition:
            self._held = False
            self._condition.notify_all()

    def locked(self) -> bool:
        return self._held

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


class Saturated(Exception):
    """La carte est restée occupée au-delà de l'attente permise à une transcription."""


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
    returning raw line segments of a map image, cutout() returning a transparent PNG, music() returning a WAV loop
    with its measures, animate() returning a WebM of the talking portrait, decode() returning audio samples and their duration and transcribe() returning text (blocking).
    An optional warm() loads Whisper at startup, behind any request already waiting."""
    # Taken inside the worker thread: a cancelled request (client gone) keeps the card until its generation ends.
    lock = PriorityLock()

    def locked(function, *args):
        with lock:
            return function(*args)

    def cost():
        return backend.transcription_seconds() if hasattr(backend, "transcription_seconds") else 1.0

    def live(budget, start, function, *args):
        # Attendre la carte tant que le calcul prévu (Whisper chargé ou permutation avec la voix) tient encore dans le
        # temps laissé ; revérifier une fois la carte obtenue, l'état a pu changer pendant l'attente.
        if not lock.acquire(LIVE, max(0.0, budget - cost() - (time.monotonic() - start))):
            raise Saturated()
        try:
            if time.monotonic() - start + cost() > budget:
                raise Saturated()
            return function(*args)
        finally:
            lock.release()

    def warm():
        try:
            locked(backend.warm)
        except Exception as error:  # PC sans réseau au premier lancement : Whisper se chargera à la première phrase
            LOG.error("transcription warm-up failed (%s)", type(error).__name__)

    def rewarm():
        """Après une musique, qui rend toute la carte : recharger Whisper derrière les demandes déjà en attente."""
        if hasattr(backend, "warm"):
            threading.Thread(target=warm, daemon=True).start()

    @asynccontextmanager
    async def lifespan(app):
        if hasattr(backend, "warm"):
            threading.Thread(target=warm, daemon=True).start()
        yield

    app = FastAPI(title="rpg-media GPU worker", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        # Jamais l'entrée en retour : elle peut être un audio, un texte ou un prompt « MJ seul ».
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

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
            audio = await exclusive(backend.clone, body.text, body.lang, reference, body.reference_text, body.seed,
                                    body.emotion)
        return Response(audio, media_type="audio/wav")

    @app.post("/image")
    async def image(body: ImageBody):
        picture = await exclusive(backend.image, body.prompt, body.width, body.height, body.seed)
        return Response(picture, media_type="image/png")

    @app.post("/music")
    async def music(body: MusicBody):
        try:
            return await compose(body)
        finally:
            rewarm()

    async def compose(body: MusicBody):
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

    @app.post("/animate")
    async def animate(body: AnimateBody):
        try:
            picture = base64.b64decode(body.image, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(422, "invalid_image") from None
        if not picture.startswith((b"\x89PNG", b"\xff\xd8\xff")) or len(picture) > MAX_MAP_BYTES:
            raise HTTPException(422, "invalid_image")
        try:
            # Même file que la voix et l'image : le moteur décharge leur modèle, puis LivePortrait tourne dans un
            # autre processus, qui rend la carte en se terminant.
            video = await exclusive(backend.animate, picture, body.seconds)
        finally:
            rewarm()
        return Response(video, media_type="video/webm")

    @app.post("/transcribe")
    async def transcribe(body: TranscribeBody):
        start = time.monotonic()
        # L'audio reste en mémoire : jamais écrit, jamais journalisé (SV-9), même en cas d'échec (nom de l'erreur seul).
        try:
            audio = base64.b64decode(body.audio, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(422, "invalid_audio") from None
        if len(audio) > MAX_AUDIO_BYTES:
            raise HTTPException(422, "audio_too_large")
        try:
            samples, seconds = await asyncio.to_thread(backend.decode, audio)  # processeur, sans attendre la carte
        except Exception:
            raise HTTPException(422, "invalid_audio") from None
        if seconds > MAX_AUDIO_SECONDS:
            raise HTTPException(422, "audio_too_long")
        try:
            text = await asyncio.to_thread(live, body.budget_s, start, backend.transcribe, samples, body.lang, body.vocabulary)
        except Saturated:
            raise HTTPException(503, "saturated") from None
        except Exception as error:
            LOG.error("transcription failed (%s)", type(error).__name__)
            raise HTTPException(500, "generation_failed") from None
        return {"text": text, "model": backend.models().get("transcription")}

    @app.post("/transcribe-session")
    async def transcribe_session(body: SessionBody):
        # Comme pour une phrase : l'audio reste en mémoire, jamais écrit ni journalisé (SV-14).
        try:
            audio = base64.b64decode(body.audio, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(422, "invalid_audio") from None
        if len(audio) > MAX_AUDIO_BYTES:
            raise HTTPException(422, "audio_too_large")
        try:
            samples, seconds = await asyncio.to_thread(backend.decode, audio)
        except Exception:
            raise HTTPException(422, "invalid_audio") from None
        if seconds > MAX_SESSION_SECONDS:
            raise HTTPException(422, "audio_too_long")
        segments = await exclusive(backend.transcribe_segments, samples, body.lang, body.vocabulary)
        return {"segments": segments, "model": backend.models().get("transcription")}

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
