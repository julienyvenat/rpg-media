"""Transcription d'une phrase dictée (CDC Saisie vocale avec Whisper) : Whisper sur le PC de calcul local (lot 1), et
OpenRouter en secours payant avec la clé du joueur (lot 3).

Synchrone et sans job : l'audio ne vit qu'en mémoire le temps de l'appel (SV-9). Au-delà du délai (4 s), la réponse
est « saturé » et l'appelant bascule sur l'API de secours si le joueur l'a acceptée, sinon sur la reconnaissance du
navigateur ou le clavier (SV-11)."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json

import httpx

from .images import THIRD_PARTY, ProviderError
from .local_gpu import LocalGpu

MAX_TEXT = 5000


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    provider: str
    model: str
    external: bool = False  # vrai seulement pour l'API de secours (lot 3) : l'audio est parti hors de chez Julien
    cost_usd: Decimal | None = None  # coût renvoyé par l'API de secours ; jamais rendu à la table (FIP-23)


class LocalTranscriber(LocalGpu):
    """faster-whisper large-v3-turbo int8 sur la GTX 1080 (banc du 26/12/2026), coût nul, rien ne sort du réseau privé.

    `timeout` borne l'appel entier ; le serveur reçoit ce délai moins `margin` (envoi de l'audio, réponse) et répond
    `saturated` dès que la phrase n'y tiendrait plus, selon ce qui occupe la carte."""
    name = "local-whisper"

    def __init__(self, *, url, transport=None, timeout=4.0, margin=0.5):
        if not 0 <= margin < timeout <= 30:
            raise ProviderError("provider_not_configured")
        super().__init__(url=url, transport=transport, timeout=timeout, max_bytes=64 * 1024)
        self.margin, self.budget = margin, min(10.0, timeout - margin)

    async def transcribe(self, audio: bytes, lang: str, vocabulary: list[str], *,
                         remaining: float | None = None) -> TranscriptionResult:
        budget = self.budget if remaining is None else min(self.budget, remaining - self.margin)
        if budget <= 0:
            raise ProviderError("transcription_saturated")
        body = {"audio": base64.b64encode(audio).decode(), "lang": lang, "vocabulary": vocabulary, "budget_s": budget}
        try:
            async with self.client(self.timeout) as client:
                # Le délai couvre l'échange entier (connexion, attente de la carte, réponse), pas chaque lecture.
                response = await asyncio.wait_for(client.post(self.url + "/transcribe", json=body), self.timeout)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise ProviderError("transcription_saturated") from None
        except Exception:
            raise ProviderError("transcription_unavailable") from None
        detail = _detail(response)
        if response.status_code == 503 and detail == "saturated":
            raise ProviderError("transcription_saturated")
        if response.status_code == 422 and detail in ("audio_too_long", "audio_too_large"):
            raise ProviderError(detail)
        if response.status_code == 422 and detail == "invalid_audio":
            raise ProviderError("audio_invalid")
        if response.status_code != 200 or len(response.content) > self.max_bytes:
            # 404 : serveur d'avant ce lot (à reconstruire) ; 500 : échec de Whisper. L'appelant bascule de même.
            raise ProviderError("transcription_unavailable")
        try:
            data = response.json()
            text, model = data["text"], data["model"]
            if not isinstance(text, str) or len(text) > MAX_TEXT or not isinstance(model, str) or not model:
                raise ValueError
        except Exception:
            raise ProviderError("transcription_unavailable") from None
        return TranscriptionResult(text, self.name, model)


@dataclass(frozen=True)
class SessionPart:
    start: float  # secondes depuis le début du morceau
    text: str
    voice: int | None = None  # voix distinguée dans un même micro, quand le modèle sait le faire (SV-12)


@dataclass(frozen=True)
class SessionResult:
    parts: list[SessionPart]
    provider: str
    model: str


MAX_SESSION_PARTS = 2000


class LocalSessionTranscriber(LocalGpu):
    """Transcription de séance après coup (lot 5, SV-12, SV-15) : un morceau de micro à la fois, avec horodatage, par
    `POST /transcribe-session` du PC. Elle attend la carte comme une image, derrière le direct ; rpg-media ne la lance
    que hors partie (`night_only`)."""
    name = "local-whisper"
    night_only = True

    def __init__(self, *, url, transport=None, timeout=600.0):
        super().__init__(url=url, transport=transport, timeout=timeout, max_bytes=1024 * 1024)

    async def transcribe_session(self, audio: bytes, lang: str, vocabulary: list[str]) -> SessionResult:
        body = {"audio": base64.b64encode(audio).decode(), "lang": lang, "vocabulary": vocabulary}
        try:
            async with self.client(self.timeout) as client:
                response = await client.post(self.url + "/transcribe-session", json=body)
        except Exception:
            raise ProviderError("transcription_unavailable") from None
        detail = _detail(response)
        if response.status_code == 422 and detail in ("audio_too_long", "audio_too_large"):
            raise ProviderError(detail)
        if response.status_code == 422 and detail == "invalid_audio":
            raise ProviderError("audio_invalid")
        if response.status_code == 500:
            raise ProviderError("transcription_failed")  # le modèle échoue sur ce morceau : il sera sauté
        if response.status_code != 200 or len(response.content) > self.max_bytes:
            # 404 : serveur d'avant ce lot, PC à reconstruire. On réessaiera plus tard, l'audio attend.
            raise ProviderError("transcription_unavailable")
        try:
            data = response.json()
            model, segments = data["model"], data["segments"]
            if not isinstance(model, str) or not model or not isinstance(segments, list) or len(segments) > MAX_SESSION_PARTS:
                raise ValueError
            parts = [SessionPart(float(item["start"]), str(item["text"]).strip()[:MAX_TEXT],
                                 int(item["voice"]) if item.get("voice") is not None else None) for item in segments]
            if any(not 0 <= part.start <= 3600 for part in parts):
                raise ValueError
        except Exception:
            raise ProviderError("transcription_unavailable") from None
        return SessionResult(parts, self.name, model)


def _detail(response):
    try:
        detail = response.json().get("detail")
    except Exception:
        return None
    return detail if isinstance(detail, str) else None


def audio_format(audio: bytes) -> str:
    """Le format de l'enregistrement pour OpenRouter (`recording()` l'a déjà reconnu) : WAV, Ogg, WebM ou MP4/AAC."""
    if audio[:4] == b"RIFF":
        return "wav"
    if audio[:4] == b"OggS":
        return "ogg"
    return "webm" if audio[:4] == b"\x1aE\xdf\xa3" else "m4a"


def prompt(vocabulary):
    """Même invite que sur le PC : les noms connus du joueur, les plus utiles en dernier (SV-8)."""
    return "Partie de jeu de rôle." + (" Noms propres : " + ", ".join(vocabulary) + "." if vocabulary else "")


class OpenRouterTranscriber:
    """SV-5 : secours payant, `POST /audio/transcriptions` d'OpenRouter avec la clé du joueur qui parle, reçue déchiffrée
    au moment de l'appel et jamais gardée. Un seul envoi, sans relance (il peut être facturé) ; le coût vient de
    `usage.cost`. Tout échec est `external_unavailable` : la table bascule sur le navigateur."""
    name = "openrouter-transcription"
    URL = "https://openrouter.ai/api/v1/audio/transcriptions"
    paid = True

    def __init__(self, *, model, estimate_usd=Decimal("0.01"), timeout=10.0, transport=None, max_bytes=64 * 1024):
        if not isinstance(model, str) or not model.strip() or not 0 < timeout <= 30 or not 0 < estimate_usd <= 1:
            raise ProviderError("provider_not_configured")
        self.model, self.estimate_usd, self.timeout = model, Decimal(estimate_usd), timeout
        self.transport, self.max_bytes = transport, max_bytes

    async def transcribe(self, audio: bytes, lang: str, vocabulary: list[str], *, api_key: str) -> TranscriptionResult:
        body = {"model": self.model, "language": lang, "prompt": prompt(vocabulary),
                "input_audio": {"data": base64.b64encode(audio).decode(), "format": audio_format(audio)}}
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout, follow_redirects=False,
                                         trust_env=False, headers={"Authorization": "Bearer " + api_key}) as client:
                async def send():
                    async with client.stream("POST", self.URL, json=body, extensions=THIRD_PARTY) as response:
                        raw = bytearray()
                        async for chunk in response.aiter_bytes():
                            raw.extend(chunk)
                            if len(raw) > self.max_bytes:
                                raise ValueError
                        return response.status_code, bytes(raw)
                status, raw = await asyncio.wait_for(send(), self.timeout)
            if 400 <= status < 500 and status not in (408, 429):
                # Clé refusée, crédit épuisé, requête invalide : refusé avant tout calcul, rien n'est facturé.
                error = ProviderError("external_unavailable")
                setattr(error, "billed", False)
                raise error
            if status != 200:
                raise ValueError
            data = json.loads(raw, parse_float=Decimal)
            text = data["text"]
            if not isinstance(text, str) or len(text) > MAX_TEXT:
                raise ValueError
        except ProviderError:
            raise
        except Exception:
            # Limite d'OpenRouter, délai, erreur du fournisseur, réponse invalide : peut-être facturé, rien d'autre ne sort.
            raise ProviderError("external_unavailable") from None
        return TranscriptionResult(text.strip(), self.name, self.model, external=True, cost_usd=_cost(data))


def _cost(data):
    """`usage.cost` en dollars, fini et positif ou nul ; inconnu sinon (la réservation garde alors son estimation)."""
    usage = data.get("usage") if isinstance(data, dict) else None
    value = usage.get("cost") if isinstance(usage, dict) else None
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        cost = Decimal(str(value))
    except InvalidOperation:
        return None
    return cost if cost.is_finite() and 0 <= cost <= 100 else None


class FakeTranscriber:
    """Texte stable, pour les tests des autres services et la démo de recette sans PC ; reprend le premier nom connu.
    `saturated` : carte toujours occupée ; `external` : secours simulé, sans hub ni clé (l'accord reste exigé)."""
    paid = False

    def __init__(self, *, saturated=False, external=False):
        self.saturated, self.external = saturated, external
        self.name = "fake-external-transcription" if external else "fake-transcription"

    async def transcribe(self, audio: bytes, lang: str, vocabulary: list[str], *,
                         remaining: float | None = None, api_key: str | None = None) -> TranscriptionResult:
        if self.saturated:
            raise ProviderError("transcription_saturated")
        if lang == "fr":
            text = f"Je m'approche et je parle à {vocabulary[0]}." if vocabulary else "Je m'approche et je parle."
        else:
            text = f"I step forward and speak to {vocabulary[0]}." if vocabulary else "I step forward and speak."
        return TranscriptionResult(text, self.name, "fake", external=self.external)

    async def transcribe_session(self, audio: bytes, lang: str, vocabulary: list[str]) -> SessionResult:
        """Séance simulée (démo, tests des autres services) : une phrase par morceau, sans PC ni attente de la nuit."""
        if self.saturated:
            raise ProviderError("transcription_saturated")
        result = await self.transcribe(audio, lang, vocabulary)
        return SessionResult([SessionPart(0.0, result.text)], self.name, "fake")
