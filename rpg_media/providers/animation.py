"""Portrait animé pré-généré (CDC Identité visuelle et sonore des PNJ v1.2, ID-14) : demande, résultat et faux fournisseur.

Le vrai fournisseur (`local-animation`, LivePortrait sur la GTX 1080) est dans `local_gpu.py` ; contrat dans
docs/local-gpu.md. Pas de repli distant : sans le PC de calcul, le portrait reste fixe.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from .images import ProviderError

EBML = b"\x1a\x45\xdf\xa3"
# LivePortrait : ~12 s de calcul par seconde de vidéo (banc du 26/12). Un calcul lancé ne s'interrompt pas : 4 min au
# plus, pour ne pas déborder longtemps sur une partie qui commence.
MAX_SECONDS = 20.0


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
    """WebM seulement (VP9, comme les effets visuels de la TV) : l'en-tête EBML."""
    if mime != "video/webm" or len(content) < 16 or not content.startswith(EBML):
        raise ProviderError("provider_invalid_response")


def fake_webm() -> bytes:
    """Un en-tête EBML de type `webm` : assez pour les tests, pas pour un lecteur."""
    return EBML + b"\x9f\x42\x82\x84webm" + b"\x00" * 8


class AnimationProvider:
    name = "animation"
    model = "animation"
    config_version = "1"
    source = "animation"
    license = "unknown"

    def validate_format(self, request) -> None:
        return None

    def cost_upper_bound(self, request) -> Decimal:
        return Decimal("0")

    async def available(self) -> bool:
        return True

    async def generate(self, portrait: bytes, seconds: float) -> AnimationResult:
        raise NotImplementedError


class FakeAnimationProvider(AnimationProvider):
    """Fixture des tests des autres services : un en-tête WebM, sans calcul."""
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
        return AnimationResult(fake_webm(), "video/webm", self.name, self.model)
