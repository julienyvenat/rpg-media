from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import io
import math
import re
import struct
from typing import Literal
import wave
from mutagen.mp3 import MP3

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from .images import THIRD_PARTY, ProviderError, omit_none


def validate_audio(content, mime):
    try:
        if mime=="audio/mpeg":
            info=MP3(io.BytesIO(content)).info
            if info.sketchy or not math.isfinite(info.length) or info.length<=0 or info.channels not in (1,2):
                raise ValueError()
            return info.length
        if mime=="audio/wav":
            with wave.open(io.BytesIO(content)) as audio:
                if (audio.getnframes()<1 or audio.getnchannels() not in (1,2)
                        or audio.getcomptype()!="NONE" or not 1<=audio.getsampwidth()<=4):
                    raise ValueError()
                expected=audio.getnframes()*audio.getnchannels()*audio.getsampwidth()
                if len(audio.readframes(audio.getnframes()))!=expected:
                    raise ValueError()
                return audio.getnframes()/audio.getframerate()
        raise ValueError()
    except Exception:
        raise ProviderError("invalid_audio") from None


class SpeechRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    text: str = Field(min_length=1,max_length=50000)
    voice_id: str = Field(default="alloy",min_length=1,max_length=100)
    lang: Literal["en","fr"] = "en"
    character_ref: str | None = Field(default=None,max_length=300)
    format: Literal["mp3","wav"] = "mp3"
    # Identité des PNJ (lot 1) : conception d'une voix ou clonage d'une voix de référence, par le fournisseur local.
    voice_design: str | None = Field(default=None,min_length=1,max_length=1000)
    reference_asset_id: str | None = Field(default=None,pattern=r"^asset/[0-9a-f-]{36}$")
    reference_text: str | None = Field(default=None,min_length=1,max_length=2000)
    seed: int | None = Field(default=None,ge=0,le=2**31-1)
    # Émotion d'une réplique fétiche (peur, colère, menace), dite par la voix clonée ; le repli générique l'ignore.
    emotion: Literal["fear","anger","threat"] | None = None

    @model_validator(mode="after")
    def one_voice_source(self):
        if self.voice_design is not None and self.reference_asset_id is not None:
            raise ValueError("Voice design and reference are exclusive")
        if (self.reference_asset_id is None) != (self.reference_text is None):
            raise ValueError("Reference requires its transcription")
        if self.emotion is not None and self.reference_asset_id is None:
            raise ValueError("Emotion requires a reference voice")
        return self

    @model_serializer(mode="wrap")
    def omit_unused_identity(self, handler):
        return omit_none(handler(self),("voice_design","reference_asset_id","reference_text","seed","emotion"))

    @property
    def identity_voice(self):
        return self.voice_design is not None or self.reference_asset_id is not None


def split_text(text: str, limit=4096) -> list[str]:
    if not text or not 1 <= limit <= 4096:
        raise ProviderError("invalid_speech")
    result=[]
    while len(text)>limit:
        window=text[:limit]
        sentences=list(re.finditer(r"[.!?…][\"'»)]*\s+",window))
        if sentences:
            cut=sentences[-1].end()
        else:
            whitespace=list(re.finditer(r"\s+",window))
            cut=whitespace[-1].end() if whitespace else limit
        result.append(text[:cut])
        text=text[cut:]
    if text:
        result.append(text)
    if len(result)>64:
        raise ProviderError("too_many_segments")
    return result


@dataclass(frozen=True)
class SpeechResult:
    content: bytes
    mime: str
    provider: str
    model: str
    cost_amount: Decimal | None
    cost_currency: str = "USD"


class SpeechProvider(ABC):
    name: str
    model: str
    config_version=1
    max_characters=4096

    def validate_format(self, request):
        if request.format not in ("mp3","wav"):
            raise ProviderError("unsupported_format")

    def cost_upper_bound(self, request):
        return None

    @abstractmethod
    async def generate(self, request: SpeechRequest) -> SpeechResult:
        raise NotImplementedError


class FakeSpeechProvider(SpeechProvider):
    name="fake-speech"
    model="deterministic-tone-v1"

    def cost_upper_bound(self, request):
        return Decimal("0")

    def validate_format(self, request):
        if request.format!="wav":
            raise ProviderError("unsupported_format")

    async def generate(self, request):
        self.validate_format(request)
        if len(request.text)>self.max_characters:
            raise ProviderError("speech_too_long")
        digest=hashlib.sha256(request.model_dump_json().encode()).digest()
        frequency=220+int.from_bytes(digest[:2],"big")%440
        frames=2205+int.from_bytes(digest[2:4],"big")%2205
        output=io.BytesIO()
        with wave.open(output,"wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(22050)
            audio.writeframes(b"".join(struct.pack("<h",int(1000*math.sin(2*math.pi*frequency*n/22050))) for n in range(frames)))
        return SpeechResult(output.getvalue(),"audio/wav",self.name,self.model,Decimal("0"))


class OpenAISpeechProvider(SpeechProvider):
    name="openai-speech"
    VOICES={"alloy","echo","fable","onyx","nova","shimmer"}
    # Public price per input character (USD): the reservation bound; the paid option stays off by default.
    PRICES={"tts-1":Decimal("0.000015"),"tts-1-hd":Decimal("0.00003")}

    def __init__(self, *, api_key: str, model="tts-1", transport=None, max_bytes=20*1024*1024):
        if not api_key or model not in ("tts-1","tts-1-hd") or max_bytes<1:
            raise ProviderError("provider_not_configured")
        self.api_key,self.model,self.transport,self.max_bytes=api_key,model,transport,max_bytes

    def validate_format(self, request):
        super().validate_format(request)
        if request.voice_id not in self.VOICES:
            raise ProviderError("unsupported_voice")

    def cost_upper_bound(self, request):
        return self.PRICES[self.model]*len(request.text)

    async def generate(self, request):
        self.validate_format(request)
        if len(request.text)>self.max_characters:
            raise ProviderError("speech_too_long")
        try:
            async with httpx.AsyncClient(transport=self.transport,timeout=60,follow_redirects=False,trust_env=False) as client:
                async with client.stream("POST","https://api.openai.com/v1/audio/speech",
                    headers={"Authorization":"Bearer "+self.api_key},
                    json={"model":self.model,"input":request.text,"voice":request.voice_id,"response_format":request.format,"speed":1.0},
                    extensions=THIRD_PARTY) as response:
                    if response.status_code in (401,403):
                        raise ProviderError("provider_unauthorized")
                    if response.status_code==429:
                        raise ProviderError("provider_rate_limited")
                    if response.status_code!=200:
                        raise ProviderError("provider_unavailable")
                    mime="audio/mpeg" if request.format=="mp3" else "audio/wav"
                    accepted=("audio/mpeg","audio/mp3") if request.format=="mp3" else ("audio/wav","audio/x-wav")
                    if response.headers.get("content-type","").split(";")[0].strip() not in accepted:
                        raise ProviderError("invalid_audio")
                    content=bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content)>self.max_bytes:
                            raise ProviderError("provider_response_too_large")
            data=bytes(content)
            validate_audio(data,mime)
            return SpeechResult(data,mime,self.name,self.model,None)
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("provider_unavailable") from None


class VoiceCatalog:
    def __init__(self, assignments=None):
        # Keys are (campaign_ref, character_ref), never a global character mapping.
        self.assignments=dict(assignments or {})
        for (campaign,character),voice in self.assignments.items():
            if not campaign or not character or not isinstance(voice,str) or not voice:
                raise ProviderError("invalid_voice_assignment")

    def apply(self, request: SpeechRequest, campaign_ref):
        if not request.character_ref:
            return request
        voice=self.assignments.get((campaign_ref,request.character_ref))
        if voice is None:
            raise ProviderError("voice_not_found")
        return request.model_copy(update={"voice_id":voice})
