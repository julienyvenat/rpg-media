"""Portrait animé pré-généré (CDC Identité visuelle et sonore des PNJ v1.2, ID-14) : demande, résultat et faux fournisseur.

Le vrai fournisseur (`local-animation`, LivePortrait sur la GTX 1080) est dans `local_gpu.py` ; contrat dans
docs/local-gpu.md. Pas de repli distant : sans le PC de calcul, le portrait reste fixe.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import struct

from pydantic import BaseModel, ConfigDict, Field

from .images import ProviderError

MAX_SECONDS = 60.0  # LivePortrait : environ 12 s de calcul par seconde de vidéo (banc du 26/12), soit 12 min au plus


class AnimationRequest(BaseModel):
    """Le portrait confirmé et l'audio d'une réplique, deux assets de préparation du même univers."""
    model_config = ConfigDict(extra="forbid")
    portrait_asset_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    voice_asset_id: str = Field(pattern=r"^[0-9a-f-]{36}$")


@dataclass(frozen=True)
class AnimationResult:
    content: bytes
    mime: str
    provider: str
    model: str


def validate_video(content: bytes, mime: str) -> None:
    """MP4 seulement : la première boîte est `ftyp`."""
    if mime != "video/mp4" or len(content) < 12 or content[4:8] != b"ftyp" or struct.unpack(">I", content[:4])[0] < 8:
        raise ProviderError("provider_invalid_response")


def fake_mp4() -> bytes:
    """Un en-tête MP4 minimal (boîtes `ftyp` et `mdat` vide) : assez pour les tests, pas pour un lecteur."""
    ftyp = b"ftypisom" + struct.pack(">I", 512) + b"isomiso2avc1mp41"
    return struct.pack(">I", len(ftyp) + 4) + ftyp + struct.pack(">I", 8) + b"mdat"


class AnimationProvider:
    name = "animation"
    model = "animation"
    config_version = "1"
    source = "animation"
    license = "unknown"

    def validate_format(self, request: AnimationRequest):
        return None

    def cost_upper_bound(self, request) -> Decimal:
        return Decimal("0")

    async def available(self) -> bool:
        return True

    async def generate(self, portrait: bytes, seconds: float) -> AnimationResult:
        raise NotImplementedError


class FakeAnimationProvider(AnimationProvider):
    """Fixture des tests des autres services : un en-tête MP4, sans calcul."""
    name = "fake-animation"
    model = "fake-animation"
    source = "Fake animation (fixture)"
    license = "CC0-1.0"

    def __init__(self, fail: str | None = None):
        self.fail = fail
        self.calls: list[float] = []

    async def generate(self, portrait, seconds):
        self.calls.append(seconds)
        if self.fail:
            raise ProviderError(self.fail)
        return AnimationResult(fake_mp4(), "video/mp4", self.name, self.model)
