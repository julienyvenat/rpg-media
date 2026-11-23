"""Piper (piper-tts >= 1.5) through its HTTP server, hosted next to rpg-media: free, local, French by default."""
from __future__ import annotations

from decimal import Decimal
import re
from urllib.parse import urlsplit

import httpx

from .images import ProviderError
from .speech import SpeechProvider, SpeechResult, validate_audio

VOICE = re.compile(r"[a-z]{2,3}_[A-Z]{2}-[a-z0-9_]{1,60}-(x_low|low|medium|high)")
DEFAULT_VOICE = "fr_FR-siwis-medium"


def piper_url(value):
    """Operator-configured origin of `python -m piper.http_server`; plain HTTP is allowed on the private network."""
    url = urlsplit(value or "")
    if (url.scheme not in ("http", "https") or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.path not in ("", "/")):
        raise ProviderError("provider_not_configured")
    return value.rstrip("/")


class PiperSpeechProvider(SpeechProvider):
    """`POST /synthesize {"text","voice"}` returns a mono 16-bit WAV; no key, no cost, no network beyond the origin.

    `voice_id` selects one of the operator's installed voices; any other value (OpenAI names such as
    `alloy`, the request default) falls back to the default voice, since Piper has few French voices."""
    name = "piper-speech"
    max_characters = 4096

    def __init__(self, *, url, voice=DEFAULT_VOICE, voices=(), transport=None, timeout=30.0, max_bytes=20*1024*1024):
        voices = tuple(dict.fromkeys((voice, *voices)))
        if not all(isinstance(v, str) and VOICE.fullmatch(v) for v in voices) or max_bytes < 1 or not 0 < timeout <= 120:
            raise ProviderError("provider_not_configured")
        self.url, self.voice, self.voices = piper_url(url), voice, voices
        self.transport, self.timeout, self.max_bytes = transport, timeout, max_bytes

    @property
    def model(self):
        return self.voice

    def validate_format(self, request):
        if request.format != "wav":
            raise ProviderError("unsupported_format")

    def cost_upper_bound(self, request):
        return Decimal("0")

    def voice_for(self, request):
        return request.voice_id if request.voice_id in self.voices else self.voice

    async def generate(self, request):
        self.validate_format(request)
        if len(request.text) > self.max_characters:
            raise ProviderError("speech_too_long")
        voice = self.voice_for(request)
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout,
                                         follow_redirects=False, trust_env=False) as client:
                async with client.stream("POST", self.url + "/synthesize",
                                         json={"text": request.text, "voice": voice}) as response:
                    if response.status_code != 200:
                        raise ProviderError("provider_unavailable")
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > self.max_bytes:
                            raise ProviderError("provider_response_too_large")
            data = bytes(content)
            validate_audio(data, "audio/wav")
            return SpeechResult(data, "audio/wav", self.name, voice, Decimal("0"), "EUR")
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("provider_unavailable") from None
