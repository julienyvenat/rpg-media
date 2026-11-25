"""Outil d'ambiance de session : scènes, narration d'ouverture, visuel, préréglages de sons.

Aucun fichier audio n'est embarqué : un préréglage de son n'est qu'une URL composée
depuis la configuration (``MEDIA_AMBIANCE_SOUND_BASE_URL`` + ``MEDIA_AMBIANCE_SOUND_PRESETS``).
La source et la licence des sons restent une décision humaine.
La narration passe par la file existante (``JobQueue.submit``), fournisseur ``fake`` par défaut.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import re
from urllib.parse import urlsplit

from .jobs import Generation, JobError

IDENT = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
PATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
MAX_SCENES = 50


class AmbianceError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class SoundPreset:
    id: str
    url: str


def _base_url(value: str) -> str:
    parts = urlsplit(value)
    host = parts.hostname or ""
    loopback = host == "localhost"
    if not loopback:
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            pass
    secure = parts.scheme == "https" or (parts.scheme == "http" and loopback)
    if (not secure or not host or parts.username or parts.password or parts.query or parts.fragment):
        raise AmbianceError("invalid_sound_base_url")
    return value if value.endswith("/") else value + "/"


def sound_presets_from_env(env) -> dict[str, SoundPreset]:
    """``MEDIA_AMBIANCE_SOUND_PRESETS`` = ``id=chemin`` séparés par des virgules ; vide = aucun son."""
    raw = (env.get("MEDIA_AMBIANCE_SOUND_PRESETS") or "").strip()
    if not raw:
        return {}
    base = env.get("MEDIA_AMBIANCE_SOUND_BASE_URL") or ""
    if not base:
        raise AmbianceError("sound_base_url_missing")
    base = _base_url(base)
    presets = {}
    for item in (part.strip() for part in raw.split(",") if part.strip()):
        ident, sep, path = item.partition("=")
        if not sep or not IDENT.match(ident) or not PATH.match(path) or ".." in path.split("/"):
            raise AmbianceError("invalid_sound_preset")
        if ident in presets:
            raise AmbianceError("duplicate_sound_preset")
        presets[ident] = SoundPreset(ident, base + path)
    return presets


@dataclass
class Scene:
    id: str
    name: str
    opening: str
    visuals: tuple[str, ...] = ()
    sound: str | None = None
    visual: str | None = field(default=None)  # visuel choisi (parmi ``visuals``)
    opened: bool = False  # tant que faux, la scène n'est visible que du MJ


class AmbianceBoard:
    def __init__(self, presets=None):
        self.presets = dict(presets or {})
        self.scenes: dict[str, Scene] = {}

    def add_scene(self, scene_id, name, opening, *, visuals=(), sound=None) -> Scene:
        if not IDENT.match(scene_id or ""):
            raise AmbianceError("invalid_scene")
        if scene_id in self.scenes:
            raise AmbianceError("scene_exists")
        if len(self.scenes) >= MAX_SCENES:
            raise AmbianceError("too_many_scenes")
        if not name or not name.strip() or not opening or not opening.strip() or len(opening) > 4096:
            raise AmbianceError("invalid_scene")
        if sound is not None and sound not in self.presets:
            raise AmbianceError("unknown_sound_preset")
        scene = Scene(scene_id, name.strip(), opening.strip(), tuple(dict.fromkeys(visuals)), sound,
                      visuals[0] if visuals else None)
        self.scenes[scene_id] = scene
        return scene

    def scene(self, scene_id) -> Scene:
        try:
            return self.scenes[scene_id]
        except KeyError:
            raise AmbianceError("scene_not_found") from None

    def select_visual(self, scene_id, asset_id) -> Scene:
        scene = self.scene(scene_id)
        if asset_id not in scene.visuals:
            raise AmbianceError("unknown_visual")
        scene.visual = asset_id
        return scene

    def sound_url(self, scene_id):
        sound = self.scene(scene_id).sound
        return self.presets[sound].url if sound else None

    async def open_scene(self, queue, principal, scene_id, *, campaign_ref, provider="fake", lang="fr"):
        """Lance la narration d'ouverture via la file existante ; un échec n'empêche pas la scène."""
        scene = self.scene(scene_id)
        scene.opened = True
        text = f"{scene.name}. {scene.opening}"
        narration = {"job_id": None, "status": "skipped", "error": None}
        try:
            job = await queue.submit(Generation(
                speech={"text": text, "lang": lang, "format": "wav"},
                provider=provider, campaign_ref=campaign_ref), principal)
            narration.update(job_id=job.id, status=job.status)
        except JobError as error:
            narration["error"] = error.code
        return {"scene": scene.id, "name": scene.name, "visual": scene.visual,
                "sound_url": self.sound_url(scene.id), "narration": narration}
