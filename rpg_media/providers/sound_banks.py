"""Banques de sons : ambiances et musiques existantes, avec source, licence et attribution (CDC Préparation, PS-4).

Une ambiance (« grotte », « taverne », « orage »…) est d'abord cherchée dans une banque, jamais générée en v1 (la musique
générée est hors périmètre) : sans résultat, le job échoue en `sound_not_found` et la scène reste jouable sans elle.

- `fake-sound-bank` : fixture déterministe pour les tests, sélection explicite seulement.
- `catalog` : sons déposés par l'opérateur (par exemple téléchargés de BigSoundBank) dans `MEDIA_SOUND_CATALOG_DIR`,
  décrits par `catalog.json` (fichier, mots-clés, titre, source, licence, attribution, URL).
- `freesound` : API v2 de Freesound (`FREESOUND_API_KEY`), aperçu MP3 haute qualité ; la licence et l'auteur viennent
  de la fiche du son.
- `sound-banks` (choix `default`) : le catalogue d'abord (local, immédiat), puis Freesound.

Catégorie `cry` (CDC Identité des PNJ, lot 4, ID-10) : cri d'animal ou de créature qui ne parle pas, son court (1 à 30 s
par défaut). Le catalogue et la fixture séparent cris et ambiances ; Freesound ne les distingue que par la durée.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import io
import json
import math
from pathlib import Path
import re
import struct
from typing import Literal
import unicodedata
from urllib.parse import urlsplit
import wave

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .images import THIRD_PARTY, ProviderError

MAX_CATALOG_BYTES = 1024 * 1024
MAX_CATALOG_ENTRIES = 5000


class SoundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=200)
    lang: Literal["en", "fr"] = "en"
    category: Literal["ambiance", "cry"] = "ambiance"
    min_seconds: int = Field(default=5, ge=1, le=600)
    max_seconds: int = Field(default=600, ge=1, le=1800)

    @model_validator(mode="before")
    @classmethod
    def short_cries(cls, value):
        if isinstance(value, dict) and value.get("category") == "cry":
            value = {"min_seconds": 1, "max_seconds": 30, **value}
        return value

    def fingerprint_dump(self) -> dict:
        """Contenu du job : une ambiance garde l'empreinte d'avant la catégorie (même requête, même job)."""
        return self.model_dump(mode="json", exclude={"category"} if self.category == "ambiance" else None)


@dataclass(frozen=True)
class SoundResult:
    content: bytes
    mime: str
    provider: str
    model: str
    title: str
    source: str
    url: str | None
    license: str
    attribution: str
    bank_id: str


def words(text: str) -> set[str]:
    """Mots-clés sans accents ni casse : « Grotte humide » et « grotte » se rejoignent."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return {word for word in re.findall(r"[a-z0-9]+", plain) if len(word) > 1}


class SoundBank(ABC):
    name: str
    model: str
    config_version = 1

    def validate_format(self, request):
        if request.min_seconds > request.max_seconds:
            raise ProviderError("invalid_sound")

    def cost_upper_bound(self, request):
        return Decimal("0")

    @abstractmethod
    async def find(self, request: SoundRequest) -> SoundResult:
        raise NotImplementedError


def tone(seed: str, seconds: float = 0.2) -> bytes:
    frequency = 110 + sum(seed.encode()) % 330
    frames = int(22050 * seconds)
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(22050)
        audio.writeframes(b"".join(struct.pack("<h", int(800 * math.sin(2 * math.pi * frequency * n / 22050)))
                                   for n in range(frames)))
    return output.getvalue()


class FakeSoundBank(SoundBank):
    """Fixture : quelques ambiances connues, CC0, son WAV synthétique. Aucun réseau."""
    name = "fake-sound-bank"
    model = "fixture-v1"
    SOUNDS = (
        ("cave", {"cave", "grotte", "caverne", "underground", "souterrain", "drip"}, "Cave drips", "ambiance"),
        ("tavern", {"tavern", "taverne", "auberge", "inn", "crowd", "foule"}, "Tavern crowd", "ambiance"),
        ("storm", {"storm", "orage", "thunder", "tonnerre", "rain", "pluie"}, "Thunderstorm", "ambiance"),
        ("forest", {"forest", "foret", "birds", "oiseaux", "wind", "vent"}, "Forest birds", "ambiance"),
        # Scène du quai de la démo de recette (« Quai des Brumes ambience ») : préprod sans banque de sons réelle.
        ("harbor", {"harbor", "harbour", "port", "quai", "quay", "fog", "brume", "brumes", "mist"}, "Foggy harbor", "ambiance"),
        ("boar", {"boar", "sanglier", "pig", "cochon", "grunt", "grognement"}, "Boar grunt", "cry"),
        ("cow", {"cow", "vache", "boeuf", "ox", "bull", "taureau", "moo"}, "Cow moo", "cry"),
        ("wolf", {"wolf", "loup", "howl", "hurlement"}, "Wolf howl", "cry"),
        ("horse", {"horse", "cheval", "neigh", "hennissement"}, "Horse neigh", "cry"),
    )

    async def find(self, request):
        self.validate_format(request)
        query = words(request.query)
        for ident, tags, title, category in self.SOUNDS:
            if category == request.category and query & tags:
                return SoundResult(tone(ident), "audio/wav", self.name, self.model, title, "Fake sound bank",
                                   f"https://sounds.invalid/{ident}", "CC0-1.0", f"{title} (fixture)", ident)
        raise ProviderError("sound_not_found")


class CatalogEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.()-]*\.(mp3|wav)$")
    category: Literal["ambiance", "cry"] = "ambiance"
    tags: list[str] = Field(min_length=1, max_length=50)
    title: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=300)
    license: str = Field(min_length=1, max_length=200)
    attribution: str = Field(min_length=1, max_length=500)
    url: str | None = Field(default=None, max_length=500, pattern=r"^https://")


class CatalogSoundBank(SoundBank):
    """Sons de banque déposés par l'opérateur, décrits par `catalog.json` ; meilleur recouvrement de mots-clés."""
    name = "catalog"

    def __init__(self, directory, *, max_bytes=20 * 1024 * 1024):
        self.directory = Path(directory)
        if self.directory.is_symlink() or not self.directory.is_dir():
            raise ProviderError("provider_not_configured")
        index = self.directory / "catalog.json"
        if index.is_symlink() or not index.is_file() or index.stat().st_size > MAX_CATALOG_BYTES:
            raise ProviderError("provider_not_configured")
        try:
            raw = json.loads(index.read_text(encoding="utf-8"))
            if not isinstance(raw, list) or len(raw) > MAX_CATALOG_ENTRIES:
                raise ValueError()
            self.entries = [CatalogEntry.model_validate(item) for item in raw]
        except Exception:
            raise ProviderError("provider_not_configured") from None
        self.max_bytes = max_bytes
        # The catalog content is part of the job fingerprint: a new catalog is a new configuration.
        digest = hashlib.sha256(index.read_bytes()).hexdigest()[:16]
        self.model = "catalog-" + digest

    async def find(self, request):
        self.validate_format(request)
        query = words(request.query)
        scored = []
        for position, entry in enumerate(self.entries):
            if entry.category != request.category:
                continue
            tags = set().union(*(words(tag) for tag in entry.tags)) | words(entry.title)
            score = len(query & tags)
            if score:
                scored.append((-score, position, entry))
        if not scored:
            raise ProviderError("sound_not_found")
        entry = min(scored)[2]
        path = self.directory / entry.file
        if path.parent != self.directory or path.is_symlink() or not path.is_file() or path.stat().st_size > self.max_bytes:
            raise ProviderError("sound_not_found")
        mime = "audio/mpeg" if entry.file.endswith(".mp3") else "audio/wav"
        return SoundResult(path.read_bytes(), mime, self.name, self.model, entry.title, entry.source, entry.url,
                           entry.license, entry.attribution, entry.file)


LICENSES = (
    ("publicdomain/zero", "CC0-1.0"),
    ("licenses/by-nc/4.0", "CC-BY-NC-4.0"), ("licenses/by-nc/3.0", "CC-BY-NC-3.0"),
    ("licenses/by/4.0", "CC-BY-4.0"), ("licenses/by/3.0", "CC-BY-3.0"),
    ("licenses/sampling+", "Sampling+"),
)


def license_name(value: str) -> str:
    for marker, name in LICENSES:
        if marker in value:
            return name
    return value[:200]


class FreesoundBank(SoundBank):
    """API v2 de Freesound : recherche texte, puis aperçu MP3 haute qualité (public, sans jeton)."""
    name = "freesound"
    model = "apiv2"
    SEARCH = "https://freesound.org/apiv2/search/text/"
    PREVIEW_HOSTS = {"cdn.freesound.org", "freesound.org"}

    def __init__(self, *, api_key: str, transport=None, max_bytes=20 * 1024 * 1024):
        if not api_key or max_bytes < 1:
            raise ProviderError("provider_not_configured")
        self.api_key, self.transport, self.max_bytes = api_key, transport, max_bytes

    async def find(self, request):
        self.validate_format(request)
        params = {"query": request.query, "page_size": "15", "fields": "id,name,username,license,url,previews,duration",
                  "filter": f"duration:[{request.min_seconds} TO {request.max_seconds}]"}
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=15, follow_redirects=False,
                                         trust_env=False) as client:
                # The key goes in the Authorization header, never in a URL that could be logged.
                response = await client.get(self.SEARCH, params=params, headers={"Authorization": "Token " + self.api_key},
                                          extensions=THIRD_PARTY)
                if response.status_code in (401, 403):
                    raise ProviderError("provider_unauthorized")
                if response.status_code == 429:
                    raise ProviderError("provider_rate_limited")
                if response.status_code != 200 or len(response.content) > 1024 * 1024:
                    raise ProviderError("provider_unavailable")
                results = response.json().get("results")
                if not isinstance(results, list):
                    raise ProviderError("provider_unavailable")
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    preview = (item.get("previews") or {}).get("preview-hq-mp3")
                    name, user, licence, page = (item.get(key) for key in ("name", "username", "license", "url"))
                    if not all(isinstance(value, str) and value for value in (preview, name, user, licence, page)):
                        continue
                    parts = urlsplit(preview)
                    if parts.scheme != "https" or parts.hostname not in self.PREVIEW_HOSTS or parts.username or parts.port:
                        continue
                    content = await self.download(client, preview)
                    return SoundResult(content, "audio/mpeg", self.name, self.model, name[:200], "Freesound",
                                       page[:500], license_name(licence), f"« {name[:300]} » par {user[:100]} (Freesound)",
                                       str(item.get("id"))[:50])
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("provider_unavailable") from None
        raise ProviderError("sound_not_found")

    async def download(self, client, url):
        async with client.stream("GET", url, extensions=THIRD_PARTY) as response:
            if response.status_code != 200:
                raise ProviderError("provider_unavailable")
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > self.max_bytes:
                    raise ProviderError("provider_response_too_large")
        return bytes(content)


class SoundBanks(SoundBank):
    """Choix `default` : chaque banque configurée dans l'ordre, la première qui trouve l'emporte."""
    name = "sound-banks"

    def __init__(self, banks):
        if not banks:
            raise ProviderError("provider_not_configured")
        self.banks = list(banks)
        self.model = "+".join(f"{bank.name}:{bank.model}" for bank in self.banks)

    async def find(self, request):
        self.validate_format(request)
        error = ProviderError("sound_not_found")
        for bank in self.banks:
            try:
                return await bank.find(request)
            except ProviderError as exc:
                if exc.code != "sound_not_found":
                    error = exc  # an unavailable bank is reported rather than a plain « not found »
        raise error
