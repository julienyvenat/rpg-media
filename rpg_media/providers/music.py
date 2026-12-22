"""Musique générée en local (CDC Musique générée en local, lot 1) : demande, résultat et faux fournisseur.

Le vrai fournisseur (`local-music`, ACE-Step 1.5 sur la GTX 1080) est dans `local_gpu.py` ; contrat dans docs/music.md.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
import hashlib
import io
import math
import struct
from typing import Literal
import wave

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .images import ProviderError

VERSION_SEED_STRIDE = 7919  # graines des versions d'une demande : seed, seed + 7919, seed + 2 × 7919
VOCALS = {"fr": "French", "en": "English"}


class LyricsApproval(BaseModel):
    """Validation des paroles par le créateur (MG-13) : qui, quand, et l'empreinte des paroles validées, mot pour mot."""
    model_config = ConfigDict(extra="forbid")
    by: str = Field(pattern=r"^user/[A-Za-z0-9_-]+$", max_length=200)  # un humain du Studio
    at: datetime
    lyrics_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Song(BaseModel):
    """Paroles d'une chanson du monde du jeu (MG-12), écrites par l'IA depuis le lore et validées par le créateur avant
    la génération (MG-13). Le codex ne la soumet qu'une fois validée et passée au filtre des lignes (MG-14)."""
    model_config = ConfigDict(extra="forbid")
    lyrics: str = Field(min_length=1, max_length=4000)
    lang: Literal["en", "fr"]
    approval: LyricsApproval

    def approved(self) -> bool:
        return hashlib.sha256(self.lyrics.encode()).hexdigest() == self.approval.lyrics_sha256

    @model_validator(mode="after")
    def approved_lyrics(self):
        if not self.approved():
            raise ValueError("lyrics_not_approved")
        return self


class MusicRequest(BaseModel):
    """Un morceau instrumental en boucle de 2 min à 2 min 40 (MG-8 : 2 à 3 min, sous le plafond des assets), en 2 ou 3
    versions (MG-6).

    `style` vient de la partie « son » de la direction artistique de l'univers quand elle existera ; d'ici là, du ton
    et du genre de l'univers (MG-7, docs/music.md). Une autre graine donne d'autres versions (« une autre version »)."""
    model_config = ConfigDict(extra="forbid")
    description: str = Field(min_length=1, max_length=500)
    style: str | None = Field(default=None, min_length=1, max_length=500)
    scene_ref: str | None = Field(default=None, pattern=r"^codex:[a-z_]+/[a-zA-Z0-9_-]+$", max_length=300)
    lang: Literal["en", "fr"] = "fr"
    bpm: int | None = Field(default=None, ge=40, le=220)
    versions: int = Field(default=3, ge=2, le=3)
    seed: int = Field(default=0, ge=0, le=2**31 - 1)
    song: Song | None = None  # chanson (MG-12, lot 5) ; par défaut, instrumental

    def prompt(self) -> str:
        """Légende donnée au modèle : la scène, le style, puis instrumental et bouclable ; pour une chanson, la langue du
        chant à la place (une chanson n'est pas bouclée)."""
        tail = ((f"song with clear {VOCALS[self.song.lang]} vocals",) if self.song
                else ("instrumental", "loopable background music"))
        return ", ".join(part for part in (self.description, self.style, *tail) if part)

    def check_lyrics(self):
        """Garde du fournisseur : jamais de chant sans paroles validées, même pour une demande construite sans
        validation (MG-13)."""
        if self.song is not None and not (isinstance(self.song.approval, LyricsApproval) and self.song.approved()):
            raise ProviderError("lyrics_not_approved")

    def seeds(self) -> list[int]:
        return [(self.seed + index * VERSION_SEED_STRIDE) % 2**31 for index in range(self.versions)]


@dataclass(frozen=True)
class MusicResult:
    content: bytes
    mime: str
    provider: str
    model: str
    seed: int
    loop: dict = field(default_factory=dict)
    song: dict = field(default_factory=dict)  # chanson : durée et début (pas de boucle)
    cost_amount: Decimal = Decimal("0")
    cost_currency: str = "EUR"


class MusicProvider:
    name = "music"
    model = "music"
    config_version = "1"
    source = "music"
    license = "unknown"

    def validate_format(self, request: MusicRequest):
        return None

    def cost_upper_bound(self, request) -> Decimal:
        return Decimal("0")

    async def generate(self, request: MusicRequest, *, seed: int) -> MusicResult:
        raise NotImplementedError


class FakeMusicProvider(MusicProvider):
    """Fixture des tests des autres services : une boucle WAV courte (accord de 2 s), différente pour chaque graine."""
    name = "fake-music"
    model = "fake-music"
    source = "Fake music (fixture)"
    license = "CC0-1.0"

    def __init__(self, fail: str | None = None):
        self.fail = fail
        self.calls: list[tuple[str, int]] = []

    async def generate(self, request, *, seed):
        request.check_lyrics()
        self.calls.append((request.prompt(), seed))
        if self.fail:
            raise ProviderError(self.fail)
        rate, seconds = 8000, 2
        base = 110 * (1 + seed % 4)
        frames = b"".join(struct.pack("<h", int(8000 * sum(math.sin(2 * math.pi * base * k * n / rate)
                                                           for k in (1, 1.5, 2))))
                          for n in range(rate * seconds))
        output = io.BytesIO()
        with wave.open(output, "wb") as file:
            file.setnchannels(1)
            file.setsampwidth(2)
            file.setframerate(rate)
            file.writeframes(frames)
        if request.song:
            return MusicResult(output.getvalue(), "audio/wav", self.name, self.model, seed,
                               song={"duration_s": float(seconds), "start_s": 0.0})
        return MusicResult(output.getvalue(), "audio/wav", self.name, self.model, seed,
                           {"duration_s": float(seconds), "start_s": 0.0, "cut_s": float(seconds), "jump_db": 0.0,
                            "similarity": 1.0})
