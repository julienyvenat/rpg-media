"""Saisie vocale (CDC Saisie vocale avec Whisper, lot 1) : une phrase dictée par un joueur, rendue en texte.

La table relaie l'audio du joueur avec son identité de service et les noms qu'il connaît (SV-8) ; rien n'est conservé :
ni audio, ni texte, ni vocabulaire, en base, sur disque ou dans un journal (SV-9). Contrat : docs/transcription.md."""
from __future__ import annotations

import asyncio
import base64
import binascii
from collections import defaultdict, deque
import os
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from rpg_media.providers.images import ProviderError
from .jobs import JobError

MAX_AUDIO_BYTES = 2 * 1024 * 1024


class TranscriptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campaign_ref: str = Field(pattern=r"^campaign/[A-Za-z0-9_-]{1,191}$")
    player_sub: str = Field(min_length=1, max_length=200)
    lang: Literal["fr", "en"] = "fr"
    vocabulary: list[Annotated[str, Field(max_length=80)]] = Field(default_factory=list, max_length=100)
    # Plafond large ici : la taille décodée est vérifiée ensuite, pour répondre `audio_too_large` (413) jusqu'à ~6 Mio ;
    # au-delà, `validation_error` (422).
    audio: str = Field(max_length=4 * MAX_AUDIO_BYTES)


def recording(audio: bytes) -> bool:
    """Ce que produit MediaRecorder (WebM/Opus, Ogg, MP4/AAC) ou un WAV ; le PC décode, rien n'est converti ici."""
    return ((audio[:4] == b"RIFF" and audio[8:12] == b"WAVE") or audio[:4] in (b"OggS", b"\x1aE\xdf\xa3")
            or audio[4:8] == b"ftyp")


class Transcription:
    def __init__(self, queue, transcriber, *, per_minute=None, clock=time.monotonic):
        self.queue, self.transcriber, self.clock = queue, transcriber, clock
        self.per_minute = per_minute if per_minute is not None else int(os.environ.get("MEDIA_TRANSCRIPTION_PER_MINUTE", "20"))
        if self.per_minute < 1:
            raise ValueError("Invalid transcription quota")
        self.recent: dict[tuple[str, str], deque] = defaultdict(deque)

    async def member(self, body):
        """SV-1 à SV-3 : seul un membre actuel de la campagne (joueur ou MJ) fait transcrire, vérifié dans le hub."""
        try:
            role = await self.queue.membership({"sub": body.player_sub}, body.campaign_ref)
        except JobError:
            raise
        except Exception:
            raise JobError("hub_unavailable") from None
        if role not in ("gm", "player"):
            raise JobError("forbidden")

    def spend(self, body):
        """Quota par joueur et par campagne, en mémoire (une minute glissante) : un micro bloqué ne sature pas la carte."""
        now, recent = self.clock(), self.recent[(body.campaign_ref, body.player_sub)]
        while recent and now - recent[0] >= 60:
            recent.popleft()
        if len(recent) >= self.per_minute:
            raise JobError("transcription_quota_exceeded")
        recent.append(now)
        return recent

    async def transcribe(self, body: TranscriptionRequest, principal):
        """Tout l'appel, hub compris, tient dans le délai (4 s) : au-delà, « saturé » et l'appelant bascule (SV-11)."""
        timeout = getattr(self.transcriber, "timeout", 4.0)
        deadline = time.monotonic() + timeout
        charged: list[tuple[deque, float]] = []
        try:
            return await asyncio.wait_for(self.answer(body, principal, deadline, charged), timeout)
        except asyncio.TimeoutError:
            self.refund(charged)
            raise ProviderError("transcription_saturated") from None

    @staticmethod
    def refund(charged):
        """Une phrase refusée « saturé » n'a rien coûté au joueur : elle sort de son quota."""
        for recent, stamp in charged:
            if stamp in recent:
                recent.remove(stamp)
        charged.clear()

    async def answer(self, body: TranscriptionRequest, principal, deadline, charged):
        # La table seule appelle (identité de service, MJ de la campagne) ; un joueur passe toujours par elle.
        await self.queue.authorize(principal, body.campaign_ref, submitting=True)
        if principal.get("sub") != "service/table":
            raise JobError("forbidden")
        await self.member(body)
        try:
            audio = base64.b64decode(body.audio, validate=True)
        except (binascii.Error, ValueError):
            raise JobError("audio_invalid") from None
        if len(audio) > MAX_AUDIO_BYTES:
            raise JobError("audio_too_large")
        if not recording(audio):
            raise JobError("audio_invalid")
        # Noms connus du joueur seulement, tels que la table les envoie : jamais complétés ici (SV-8).
        vocabulary = list(dict.fromkeys(name.strip() for name in body.vocabulary if name.strip()))
        if self.transcriber is None:
            raise ProviderError("transcription_unavailable")
        recent = self.spend(body)
        charged.append((recent, recent[-1]))
        try:
            # Le PC ne reçoit que le temps qui reste après le hub : il ne calcule pas une phrase déjà abandonnée.
            return await self.transcriber.transcribe(audio, body.lang, vocabulary, remaining=deadline - time.monotonic())
        except ProviderError as error:
            if error.code == "transcription_saturated":
                self.refund(charged)
            raise
