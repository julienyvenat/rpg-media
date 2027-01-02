"""Fiche « direction artistique » de l'univers, appliquée à chaque génération d'image (CDC « Direction artistique par
univers », lot 1 : DAU-5, DAU-6, DAU-8).

rpg-media lit la partie « images » de la fiche auprès du codex (`GET /api/v1/universes/{slug}/art-direction/generation`,
réservé au compte `service/media`), avec un jeton de service d'audience `rpg-codex`. Elle remplace le rendu des styles
fixes ; le type de vue des cartes reste celui de la charte (styles.py). Fiche absente, vide ou invalide, codex injoignable
ou grant manquant : aucune fiche, la charte s'applique telle quelle (§7 Repli) et la génération continue.

Le texte de la fiche n'entre que dans la consigne du modèle, jamais dans une vue : le média n'en garde que la révision et
l'empreinte de la partie appliquée (§7 Sécurité). Textes FR et EN : l'anglais, sinon le français.

Lot 3 (DAU-12) : avec `subject_ref` (le PNJ, le lieu ou la scène généré), le codex rend aussi la précision de style de
l'élément. `complete` s'ajoute à la partie « images » (à la charte si la fiche est vide), `replace` la remplace pour cet
élément. Précision invalide : ignorée, la fiche ou la charte s'applique seule. Sa révision et son empreinte entrent dans
l'empreinte du job ; sans précision, rien ne change (mêmes jobs qu'avant le lot).
"""
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, replace
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .observability import current_request_id
from .service_token import ServiceTokenProvider

log = logging.getLogger("rpg.media")

UNIVERSE = re.compile(r"codex:universe/([a-z0-9]+(?:[_-][a-z0-9]+)*)")
SUBJECT = re.compile(r"codex:(?:npc|location|scene)/[a-z0-9]+(?:[_-][a-z0-9]+)*")
MAX_TEXT = 2000
MAX_RESPONSE_BYTES = 65536


class Localized(BaseModel):
    model_config = ConfigDict(extra="ignore")
    en: str | None = Field(default=None, max_length=MAX_TEXT)
    fr: str | None = Field(default=None, max_length=MAX_TEXT)

    def text(self):
        for value in (self.en, self.fr):
            value = " ".join((value or "").split())
            if value:
                return value
        return None


class ImagesPart(BaseModel):
    model_config = ConfigDict(extra="ignore")  # `references` : pas encore passées au modèle
    style: Localized | None = None
    palette: list[str] = Field(default_factory=list, max_length=8)
    avoid: Localized | None = None


class PrecisionPart(BaseModel):
    model_config = ConfigDict(extra="ignore")
    mode: str = Field(pattern=r"^(complete|replace)$")
    revision: int = Field(ge=1, strict=True)
    text: Localized


class Sheet(BaseModel):
    model_config = ConfigDict(extra="ignore")
    revision: int | None = Field(ge=1, strict=True)
    source: str = Field(pattern=r"^(universe|campaign)$")
    images: ImagesPart


@dataclass(frozen=True)
class Precision:
    """Précision de style de l'élément généré (lot 3)."""
    revision: int
    mode: str
    text: str


@dataclass(frozen=True)
class ArtDirection:
    """Partie « images » appliquée et précision de l'élément : au moins un élément non vide. `revision` : None quand
    seule la précision s'applique (fiche vide)."""
    revision: int | None
    source: str
    style: str | None
    palette: tuple[str, ...]
    avoid: str | None
    precision: Precision | None = None
    sheet: "ArtDirection | None" = None  # la fiche qu'une précision `replace` écarte : le repli si la consigne déborde

    @classmethod
    def read(cls, value):
        """Réponse du codex -> fiche à appliquer, ou None (vide ou invalide : la charte)."""
        try:
            sheet = Sheet.model_validate(value)
        except (ValidationError, TypeError, ValueError):
            return None
        images = sheet.images
        if any(not re.fullmatch(r"#[0-9a-fA-F]{6}", color) for color in images.palette):
            return None
        precision = None
        try:
            part = PrecisionPart.model_validate(value.get("precision"))
            text = part.text.text()
            precision = Precision(part.revision, part.mode, text) if text else None
        except (ValidationError, TypeError, ValueError):
            pass  # §7 Repli : sans précision lisible, la fiche seule
        full = cls(sheet.revision, sheet.source, images.style.text() if images.style else None, tuple(images.palette),
                   images.avoid.text() if images.avoid else None)
        if sheet.revision is None:
            art = cls(sheet.revision, sheet.source, None, (), None, precision)
        elif precision is not None and precision.mode == "replace":
            art = cls(sheet.revision, sheet.source, None, (), None, precision, full)
        else:
            art = replace(full, precision=precision)
        return art if art.style or art.palette or art.avoid or art.precision else None

    @property
    def replaces_charter(self):
        """La fiche, ou une précision qui la remplace, prend la place du rendu des styles fixes ; une précision qui
        complète une fiche vide s'ajoute à la charte."""
        return bool(self.style or self.palette or self.avoid or self.precision and self.precision.mode == "replace")

    def without_precision(self):
        art = self.sheet or ArtDirection(self.revision, self.source, self.style, self.palette, self.avoid)
        return art if self.revision is not None and (art.style or art.palette or art.avoid) else None

    def used(self):
        """Ce que le média garde (DAU-8) : révision, fiche lue et empreinte de la partie appliquée, jamais son texte ;
        avec une précision, sa révision, son mode et son empreinte."""
        applied = json.dumps([self.style, list(self.palette), self.avoid], ensure_ascii=False, separators=(",", ":"))
        used = {"revision": self.revision, "source": self.source,
                "images_sha256": hashlib.sha256(applied.encode()).hexdigest()}
        if self.precision is not None:
            used["precision"] = {"revision": self.precision.revision, "mode": self.precision.mode,
                                 "sha256": hashlib.sha256(self.precision.text.encode()).hexdigest()}
        return used


def compose(art: ArtDirection) -> str:
    """Consigne du modèle tirée de la fiche et de la précision de l'élément."""
    parts = []
    if art.style:
        parts.append(f"Art direction: {art.style.rstrip('.')}.")
    if art.palette:
        parts.append("Color palette: " + ", ".join(art.palette) + ".")
    if art.avoid:
        parts.append(f"Avoid: {art.avoid.rstrip('.')}.")
    if art.precision:
        parts.append(f"Subject style: {art.precision.text.rstrip('.')}.")
    return " ".join(parts)


async def no_art_direction(universe_ref, campaign_ref, subject_ref=None):
    return None


def origin(url, development):
    """Origine HTTPS sans chemin ; HTTP seulement vers la boucle locale en développement (comme le client du hub)."""
    parts = urlsplit(url or "")
    if (parts.path not in ("", "/") or parts.query or parts.fragment or "@" in parts.netloc or not parts.hostname
            or not (parts.scheme == "https" or parts.scheme == "http" and development
                    and parts.hostname in ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("Invalid origin")
    return f"{parts.scheme}://{parts.netloc}"


class CodexArtDirection:
    """Lecture de la fiche auprès du codex ; toute erreur donne None, journalisée sans contenu."""

    def __init__(self, codex_origin, hub_origin, secret_file, *, transport=None, timeout=3.0, development=False):
        """Origines invalides (HTTP hors boucle locale en développement, chemin…) : ValueError au démarrage."""
        self.origin = origin(codex_origin, development)
        self.transport, self.timeout = transport, timeout
        self.token = ServiceTokenProvider(origin(hub_origin, development), secret_file, transport=transport,
                                          audience="rpg-codex", scopes=["codex:read"])

    @classmethod
    def from_env(cls, *, development=False, transport=None):
        """`MEDIA_CODEX_ORIGIN` vide ou sans secret hub : pas de lecture, la charte s'applique."""
        codex, secret = os.environ.get("MEDIA_CODEX_ORIGIN", ""), os.environ.get("MEDIA_HUB_SECRET_FILE")
        if not codex or not secret:
            return no_art_direction
        return cls(codex, os.environ.get("MEDIA_HUB_ORIGIN", "https://hub.jdr.yvenat.eu"), secret, transport=transport,
                   development=development)

    async def __call__(self, universe_ref, campaign_ref, subject_ref=None):
        match = UNIVERSE.fullmatch(universe_ref or "")
        if match is None:
            return None
        try:
            token = await self.token()
            params = {"campaign_ref": campaign_ref} if campaign_ref else {}
            if SUBJECT.fullmatch(subject_ref or ""):
                params["subject_ref"] = subject_ref
            request_id = current_request_id()
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False, follow_redirects=False,
                                         transport=self.transport) as client:
                response = await client.get(
                    f"{self.origin}/api/v1/universes/{quote(match.group(1))}/art-direction/generation", params=params or None,
                    headers={"Authorization": "Bearer " + token, **({"X-Request-ID": request_id} if request_id else {})})
            if response.status_code != 200 or len(response.content) > MAX_RESPONSE_BYTES:
                raise ValueError(f"status {response.status_code}")
            art = ArtDirection.read(response.json())
        except Exception as error:
            log.warning("Art direction unavailable, common charter applied",
                        extra={"event": "art_direction_unavailable", "error_type": type(error).__name__})
            return None
        return art
