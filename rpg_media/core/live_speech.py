"""Live narration voice for the table: one sentence in, audio out, no job, asset or stored text.

The table shows the text at once and asks for each sentence in turn (VOX-3); it falls back to the
browser voice when this call fails or is slow (VOX-2), so there is no retry and a short bound here."""
from __future__ import annotations

import asyncio
from decimal import Decimal
import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session

from rpg_media.providers.images import ProviderError
from rpg_media.providers.speech import SpeechProvider, SpeechRequest, validate_audio
from .jobs import JobError, committed_micros
from .models import LiveSpeechSpend

LIVE_PROVIDERS = ("piper-speech", "openai-speech", "fake-speech")


class LiveSpeechRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campaign_ref: str = Field(pattern=r"^campaign/[A-Za-z0-9_-]{1,191}$")
    text: str = Field(min_length=1, max_length=1000)
    lang: Literal["fr", "en"] = "fr"
    provider: Literal["piper-speech", "openai-speech", "fake-speech"] | None = None


class LiveSpeech:
    def __init__(self, queue, *, timeout=None):
        self.queue = queue
        self.timeout = timeout if timeout is not None else float(os.environ.get("MEDIA_LIVE_SPEECH_TIMEOUT", "8"))
        if not 0 < self.timeout <= 60:
            raise ValueError("Invalid live speech timeout")

    def provider(self, name):
        name = name or getattr(self.queue.providers, "live_speech_provider", "piper-speech")
        provider = self.queue.providers.get(name)
        if name not in LIVE_PROVIDERS or not isinstance(provider, SpeechProvider) or provider.name != name:
            raise JobError("provider_unavailable")
        return provider

    def reserve(self, provider, request, body, principal):
        """Paid providers reserve their upper bound against the same global budget as jobs, before the call."""
        bound = provider.cost_upper_bound(request)
        if bound is not None and bound == 0:
            return
        micros = self.queue.limits.euros(bound, "USD")
        with Session(self.queue.store.engine) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if committed_micros(session) + micros > self.queue.limits.euros(self.queue.limits.global_eur, "EUR"):
                raise JobError("budget_exceeded")
            session.add(LiveSpeechSpend(provider=provider.name, campaign_ref=body.campaign_ref, owner_sub=principal["sub"],
                                        characters=len(request.text), estimated_eur_micros=micros))
            session.commit()

    async def synthesize(self, body: LiveSpeechRequest, principal):
        # Same rule as a job: media:generate and a current campaign role (the table's service identity is GM).
        await self.queue.authorize(principal, body.campaign_ref, submitting=True)
        if not body.text.strip():
            raise JobError("invalid_speech")
        provider = self.provider(body.provider)
        request = SpeechRequest(text=body.text, lang=body.lang, format="mp3" if provider.name == "openai-speech" else "wav")
        provider.validate_format(request)
        self.reserve(provider, request, body, principal)
        try:
            result = await asyncio.wait_for(provider.generate(request), self.timeout)
        except asyncio.TimeoutError:
            raise ProviderError("provider_unavailable") from None
        validate_audio(result.content, result.mime)
        return result
