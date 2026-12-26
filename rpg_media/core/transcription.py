"""Saisie vocale (CDC Saisie vocale avec Whisper, lot 1) : une phrase dictée par un joueur, rendue en texte.

La table relaie l'audio du joueur avec son identité de service et les noms qu'il connaît (SV-8) ; rien n'est conservé :
ni audio, ni texte, ni vocabulaire, en base, sur disque ou dans un journal (SV-9). Lot 3 : carte saturée ou PC absent,
secours par OpenRouter avec la clé du joueur et sous ses plafonds, seulement s'il l'a accepté (SV-5, SV-11).
Contrat : docs/transcription.md."""
from __future__ import annotations

import asyncio
import base64
import binascii
from decimal import Decimal
from collections import defaultdict, deque
import os
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from rpg_media.providers.images import ProviderError
from .jobs import JobError
from .observability import LOGGER

MAX_AUDIO_BYTES = 2 * 1024 * 1024
MAX_SECONDS = 30
MAX_EXTERNAL_COMPRESSED = 480 * 1024


class TranscriptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campaign_ref: str = Field(pattern=r"^campaign/[A-Za-z0-9_-]{1,191}$")
    player_sub: str = Field(min_length=1, max_length=200)
    lang: Literal["fr", "en"] = "fr"
    vocabulary: list[Annotated[str, Field(max_length=80)]] = Field(default_factory=list, max_length=100)
    # Plafond large ici : la taille décodée est vérifiée ensuite, pour répondre `audio_too_large` (413) jusqu'à ~6 Mio ;
    # au-delà, `validation_error` (422).
    audio: str = Field(max_length=4 * MAX_AUDIO_BYTES)
    # SV-5 : le joueur a accepté, sur l'écran de la table, que son audio parte à l'extérieur pour cette séance. Sans cet
    # accord, rien ne sort de chez Julien, même carte saturée.
    external_consent: bool = False


def recording(audio: bytes) -> bool:
    """Ce que produit MediaRecorder (WebM/Opus, Ogg, MP4/AAC) ou un WAV ; le PC décode, rien n'est converti ici."""
    return ((audio[:4] == b"RIFF" and audio[8:12] == b"WAVE") or audio[:4] in (b"OggS", b"\x1aE\xdf\xa3")
            or audio[4:8] == b"ftyp")


def short_enough(audio: bytes) -> bool:
    """Avant un envoi à l'extérieur, la durée que le PC mesure au décodage : exacte pour un WAV (en-tête), bornée par la
    taille pour un format compressé (30 s à 128 kbit/s, le débit par défaut de MediaRecorder, tiennent en 480 Kio)."""
    if audio[:4] != b"RIFF":
        return len(audio) <= MAX_EXTERNAL_COMPRESSED
    rate = size = None
    position = 12
    while position + 8 <= len(audio) and (rate is None or size is None):
        chunk, length = audio[position:position + 4], int.from_bytes(audio[position + 4:position + 8], "little")
        if chunk == b"fmt " and length >= 16:
            # Calculé comme le décodeur (fréquence × voies × bits), jamais lu dans le champ « débit », falsifiable.
            channels = int.from_bytes(audio[position + 10:position + 12], "little")
            frequency = int.from_bytes(audio[position + 12:position + 16], "little")
            bits = int.from_bytes(audio[position + 22:position + 24], "little")
            rate = frequency * channels * bits // 8
        elif chunk == b"data":
            size = length
        position += 8 + length + length % 2
    return rate is not None and rate > 0 and size is not None and size / rate <= MAX_SECONDS


# Ce qui ouvre le secours (SV-11) : carte saturée ou PC absent ; jamais un refus (droits, audio, quota, hub).
FALLBACK = ("transcription_saturated", "transcription_unavailable")
# Refus avant tout envoi à OpenRouter : la phrase ne compte pas dans le quota.
NOT_SENT = ("external_key_missing", "external_cap_reached", "external_unavailable")


class Transcription:
    def __init__(self, queue, transcriber, *, per_minute=None, clock=time.monotonic, external=None):
        self.queue, self.transcriber, self.clock, self.external = queue, transcriber, clock, external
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
        checked: dict = {}
        try:
            return await asyncio.wait_for(self.answer(body, principal, deadline, charged, checked), timeout)
        except asyncio.TimeoutError:
            self.refund(charged)
            failure = ProviderError("transcription_saturated")
        except ProviderError as error:
            if error.code not in FALLBACK:
                raise
            failure = error
        # Secours seulement avec l'accord du joueur, et une fois ses droits et son audio vérifiés (`checked`).
        if not body.external_consent or self.external is None or not checked:
            raise failure
        self.refund(charged)
        # 30 s au plus, comme sur le PC : jamais plus de la voix du joueur ne part à l'extérieur.
        if not short_enough(checked["audio"]):
            raise JobError("audio_too_long")
        return await self.fallback(body, checked["audio"], checked["vocabulary"])

    async def fallback(self, body, audio, vocabulary):
        """SV-5 : la phrase part à OpenRouter avec la clé du joueur, réservée d'abord sous ses plafonds dans le hub."""
        recent = self.spend(body)
        charged = [(recent, recent[-1])]
        state: dict = {}
        try:
            result = await asyncio.wait_for(self.external_call(body, audio, vocabulary, state),
                                            getattr(self.external, "timeout", 10.0) + 5)
        except asyncio.TimeoutError:
            failure = ProviderError("external_unavailable")
        except (JobError, ProviderError) as error:
            failure = error
        else:
            if state.get("reservation"):
                # Hors du délai du secours : la phrase est payée, une confirmation lente du hub ne la change jamais en 503.
                if result.cost_usd is not None:
                    await self.settle(state["reservation"], result.cost_usd)
                # Fournisseur et coût tracés ; jamais l'audio, le texte ni le vocabulaire (SV-9).
                LOGGER.info("External transcription", extra={
                    "event": "transcription_external", "campaign": body.campaign_ref, "provider": result.provider,
                    "model": result.model, "cost_usd": str(result.cost_usd) if result.cost_usd is not None else None})
            return result
        # Rien n'est parti : la phrase ne compte pas. Rien n'est parti ou OpenRouter a refusé sans facturer (clé refusée,
        # crédit épuisé, requête invalide) : la réservation est remise à zéro. Sinon (délai, 5xx, réponse invalide), elle
        # peut avoir été facturée : l'estimation reste comptée sous les plafonds du joueur.
        if not state.get("sent"):
            self.refund(charged)
        if state.get("reservation") and (not state.get("sent") or state.get("billed") is False):
            await self.settle(state["reservation"], Decimal("0"))
        raise failure

    async def settle(self, reservation, cost):
        try:
            await asyncio.wait_for(self.queue.membership.settle_transcription(reservation, cost), 5)
        except Exception:
            pass  # l'estimation reste comptée sous les plafonds du joueur

    async def external_call(self, body, audio, vocabulary, state):
        if not getattr(self.external, "paid", True):  # secours simulé (démo sans clé)
            return await self.external.transcribe(audio, body.lang, vocabulary)
        reserve = getattr(self.queue.membership, "transcription_key", None)
        cipher = getattr(self.queue, "cipher", None)
        if reserve is None or cipher is None:
            raise JobError("external_unavailable")
        ciphertext, state["reservation"] = await reserve(body.player_sub, body.campaign_ref, self.external.model,
                                                         self.external.estimate_usd)
        try:
            key = cipher.decrypt(ciphertext.encode()).decode()
        except Exception:
            raise JobError("external_unavailable") from None
        state["sent"] = True
        try:
            return await self.external.transcribe(audio, body.lang, vocabulary, api_key=key)
        except ProviderError as error:
            state["billed"] = getattr(error, "billed", None)
            raise

    @staticmethod
    def refund(charged):
        """Une phrase refusée « saturé » n'a rien coûté au joueur : elle sort de son quota."""
        for recent, stamp in charged:
            if stamp in recent:
                recent.remove(stamp)
        charged.clear()

    async def answer(self, body: TranscriptionRequest, principal, deadline, charged, checked):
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
        checked.update(audio=audio, vocabulary=vocabulary)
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
