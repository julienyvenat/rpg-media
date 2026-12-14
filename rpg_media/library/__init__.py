"""Bibliothèque libre de droits du pupitre d'ambiance (CDC Pupitre d'ambiance, lot 0, PA-10 à PA-13).

`library.json` décrit chaque piste (§9 : source, ambiance, style, durée, licence) ; les fichiers sont téléchargés par
`rpg-media library fetch` (voir `fetch.py`), vérifiés par sha256, puis servis par la plateforme elle-même. Aucune piste
n'entre sans licence libre vérifiée, URL de licence, attribution FR/EN et date de vérification.
"""
from __future__ import annotations

from importlib import resources
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Ambiances : modes (narration, exploration, combat), tons (calme, tension, mystère, victoire, repos) et lieux (PA-1).
AMBIANCES = {
    "narration": {"fr": "Narration", "en": "Narration"},
    "exploration": {"fr": "Exploration", "en": "Exploration"},
    "combat": {"fr": "Combat", "en": "Combat"},
    "calme": {"fr": "Calme", "en": "Calm"},
    "tension": {"fr": "Tension", "en": "Tension"},
    "mystere": {"fr": "Mystère", "en": "Mystery"},
    "victoire": {"fr": "Victoire", "en": "Victory"},
    "repos": {"fr": "Repos", "en": "Rest"},
    "taverne": {"fr": "Taverne animée", "en": "Lively tavern"},
}
STYLES = {
    "medieval": {"fr": "Médiéval", "en": "Medieval"},
    "celtique": {"fr": "Celtique", "en": "Celtic"},
    "epique": {"fr": "Épique", "en": "Epic"},
    "sombre": {"fr": "Sombre", "en": "Dark"},
    "nature": {"fr": "Nature", "en": "Nature"},
}
# Modes de la table (PA-1) : chaque style musical a au moins une musique pour chacun (lot 4, PA-4).
MODES = ("narration", "exploration", "combat")
# Style joué quand l'univers n'en donne pas : la fiche de direction artistique de l'univers (CDC « Direction artistique
# par univers », partie « son ») n'existe pas encore ; rpg-table la lira à cet endroit (docs/library.md, « Style »).
DEFAULT_STYLE = "medieval"
# Familles de coups (§5.3, « les coups ont leurs bruitages ») : rpg-table joue un bruitage court de la famille à chaque
# coup résolu (docs/ambiance.md de rpg-table). Un bruitage seulement.
CUES = {
    "hit": {"fr": "Coup porté", "en": "Hit"},
    "miss": {"fr": "Coup manqué", "en": "Miss"},
    "critical": {"fr": "Coup critique", "en": "Critical hit"},
    "heal": {"fr": "Soin", "en": "Healing"},
    "spell": {"fr": "Sort", "en": "Spell"},
    "burst": {"fr": "Explosion", "en": "Burst"},
}
# Licences libres admises : diffusion et usage commercial permis, attribution tracée quand elle est due.
LICENSES = ("CC0-1.0", "CC-BY-3.0", "CC-BY-4.0")


class Attribution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    en: str = Field(min_length=1, max_length=500)
    fr: str = Field(min_length=1, max_length=500)


class Track(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^track/[a-z0-9]+(-[a-z0-9]+)*$", max_length=100)
    kind: Literal["music", "sfx"]
    title: str = Field(min_length=1, max_length=200)
    author: str = Field(min_length=1, max_length=200)
    ambiances: tuple[Literal[tuple(AMBIANCES)], ...] = Field(min_length=1)
    style: Literal[tuple(STYLES)]
    duration_seconds: int = Field(gt=0, le=3600)
    license: Literal[LICENSES]
    license_url: str = Field(pattern=r"^https://creativecommons\.org/")
    attribution: Attribution
    source: str = Field(min_length=1, max_length=100)
    page_url: str = Field(pattern=r"^https://", max_length=500)
    download_url: str = Field(pattern=r"^https://", max_length=500)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, le=50 * 1024 * 1024)
    verified_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    cues: tuple[Literal[tuple(CUES)], ...] = ()

    @model_validator(mode="after")
    def _cues_are_sfx(self):
        if self.cues and self.kind != "sfx":
            raise ValueError("cues: sfx only")
        return self

    @property
    def slug(self) -> str:
        return self.id.split("/", 1)[1]

    @property
    def filename(self) -> str:
        return self.slug + ".mp3"


class Library:
    def __init__(self, tracks):
        self._tracks = list(tracks)
        self._by_id = {t.id: t for t in self._tracks}
        if len(self._by_id) != len(self._tracks):
            raise ValueError("duplicate track id")

    def tracks(self, *, ambiance=None, style=None, kind=None) -> list[Track]:
        return [t for t in self._tracks if (ambiance is None or ambiance in t.ambiances)
                and (style is None or t.style == style) and (kind is None or t.kind == kind)]

    def get(self, ident: str) -> Track | None:
        return self._by_id.get(ident)


def load_library(path: str | Path | None = None) -> Library:
    """Charge le manifeste (celui du paquet par défaut) ; un manifeste invalide lève une erreur au démarrage."""
    text = Path(path).read_text(encoding="utf-8") if path else \
        resources.files(__name__).joinpath("library.json").read_text(encoding="utf-8")
    return Library(Track.model_validate(item) for item in json.loads(text))
