"""Transcription d'une phrase dictée (CDC Saisie vocale avec Whisper, lot 1) : Whisper sur le PC de calcul local.

Synchrone et sans job : l'audio ne vit qu'en mémoire le temps de l'appel (SV-9). Au-delà du délai (4 s), la réponse
est « saturé » et l'appelant bascule sur la reconnaissance du navigateur ou le clavier (SV-11)."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass

import httpx

from .images import ProviderError
from .local_gpu import LocalGpu

MAX_TEXT = 5000


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    provider: str
    model: str
    external: bool = False  # vrai seulement pour l'API de secours (lot 3) : l'audio est parti hors de chez Julien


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


def _detail(response):
    try:
        detail = response.json().get("detail")
    except Exception:
        return None
    return detail if isinstance(detail, str) else None


class FakeTranscriber:
    """Texte stable, pour les tests des autres services et la démo de recette sans PC ; reprend le premier nom connu."""
    name = "fake-transcription"

    async def transcribe(self, audio: bytes, lang: str, vocabulary: list[str], *,
                         remaining: float | None = None) -> TranscriptionResult:
        if lang == "fr":
            text = f"Je m'approche et je parle à {vocabulary[0]}." if vocabulary else "Je m'approche et je parle."
        else:
            text = f"I step forward and speak to {vocabulary[0]}." if vocabulary else "I step forward and speak."
        return TranscriptionResult(text, self.name, "fake")
