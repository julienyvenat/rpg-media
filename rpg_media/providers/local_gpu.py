"""Local GPU server (dedicated GTX 1080, CDC identité des PNJ, lot 1): NPC voices and SD 1.5 portraits, cost 0.

The server (`gpu-worker/`) runs one job at a time and keeps one model in VRAM; see docs/local-gpu.md for its contract.
"""
from __future__ import annotations

import base64
import json
import math
from decimal import Decimal

import httpx

from .animation import AnimationProvider, AnimationResult, validate_video
from .images import ImageProvider, ImageResult, ProviderError, finish_image
from .music import MusicProvider, MusicResult
from .piper_speech import piper_url
from .speech import SpeechProvider, SpeechResult, validate_audio


class LocalGpu:
    """Shared HTTP client settings; plain HTTP is allowed because the server is only reachable on the private network."""

    def __init__(self, *, url, transport=None, timeout=600.0, max_bytes=20*1024*1024):
        if max_bytes < 1 or not 0 < timeout <= 3600:
            raise ProviderError("provider_not_configured")
        self.url, self.transport, self.timeout, self.max_bytes = piper_url(url), transport, timeout, max_bytes

    def client(self, timeout):
        return httpx.AsyncClient(transport=self.transport, timeout=timeout, follow_redirects=False, trust_env=False)

    async def available(self) -> bool:
        """Quick health check used to choose between the local server and the fallback at submission."""
        try:
            async with self.client(5.0) as client:
                return (await client.get(self.url + "/health")).status_code == 200
        except Exception:
            return False

    async def health(self, timeout=2.0) -> dict | None:
        """Corps de `/health` (occupation, mémoire de la carte) pour la page santé, ou None si le serveur ne répond pas."""
        try:
            async with self.client(timeout) as client:
                response = await client.get(self.url + "/health")
            body = response.json() if response.status_code == 200 else None
            return body if isinstance(body, dict) else None
        except Exception:
            return None

    async def post(self, path, body) -> bytes:
        return (await self.exchange(path, body))[0]

    async def exchange(self, path, body) -> tuple[bytes, httpx.Headers]:
        """Corps et en-têtes de la réponse ; un 409 `loop_not_found` (musique) garde son code, tout autre échec devient
        `provider_unavailable`."""
        try:
            async with self.client(self.timeout) as client:
                async with client.stream("POST", self.url + path, json=body) as response:
                    if response.status_code == 409 and path == "/music":
                        raise ProviderError("loop_not_found")
                    if response.status_code != 200:
                        raise ProviderError("provider_unavailable")
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > self.max_bytes:
                            raise ProviderError("provider_response_too_large")
            return bytes(content), response.headers
        except ProviderError:
            raise
        except Exception:
            raise ProviderError("provider_unavailable") from None


class LocalSpeechProvider(LocalGpu, SpeechProvider):
    """Voice design (Qwen3-TTS 1.7B VoiceDesign) or cloning of a confirmed reference voice (Fish Speech S1-mini, with
    the emotion marker of a signature line), fp32."""
    name = "local-speech"
    model = "qwen3-tts-1.7b-fish-s1-mini"
    # A designed voice must come from a single segment; lines are short anyway (about 23 s of GPU per 6 s of audio).
    max_characters = 1000

    def validate_format(self, request):
        if request.format != "wav":
            raise ProviderError("unsupported_format")
        if not request.identity_voice:
            raise ProviderError("unsupported_voice")

    def cost_upper_bound(self, request):
        return Decimal("0")

    async def generate(self, request, *, reference_audio: bytes | None = None):
        self.validate_format(request)
        if len(request.text) > self.max_characters:
            raise ProviderError("speech_too_long")
        body = {"text": request.text, "lang": request.lang, "seed": request.seed or 0}
        if request.voice_design is not None:
            body.update(mode="design", voice_design=request.voice_design)
        else:
            if not reference_audio:
                raise ProviderError("unsupported_voice")
            body.update(mode="clone", reference_text=request.reference_text,
                        reference_audio=base64.b64encode(reference_audio).decode())
            if request.emotion is not None:
                body["emotion"] = request.emotion
        data = await self.post("/speech", body)
        validate_audio(data, "audio/wav")
        return SpeechResult(data, "audio/wav", self.name, self.model, Decimal("0"), "EUR")


class LocalImageProvider(LocalGpu, ImageProvider):
    """Stable Diffusion 1.5, fp32: the server draws at half size (SD 1.5 native resolution) and upscales to the request."""
    name = "local-image"
    model = "stable-diffusion-v1-5"
    estimated_cost = Decimal("0")

    def cost_upper_bound(self, request):
        return Decimal("0")

    async def generate(self, request):
        self.validate_format(request)
        data = await self.post("/image", {"prompt": request.prompt, "width": request.width, "height": request.height,
                                          "seed": request.seed or 0})
        return ImageResult(finish_image(data, request), "image/png", self.name, self.model, Decimal("0"), "EUR")


class LocalMusicProvider(LocalGpu, MusicProvider):
    """ACE-Step 1.5 turbo (MIT), bf16 + délestage, dans un processus à part du serveur (CDC Musique générée, lot 1).

    Le serveur demande 3 min au modèle et rend une boucle WAV de 120 à 160 s déjà coupée et fondue (MG-8), essayée
    avec une seconde graine si besoin ; sinon 409 `loop_not_found`. Pas de repli : la bibliothèque libre reste la
    source."""
    name = "local-music"
    model = "ace-step-1.5-turbo"
    source = "ACE-Step 1.5 (généré sur le PC de calcul local)"
    license = "MIT"

    def __init__(self, *, url, transport=None, timeout=1800.0, max_bytes=20 * 1024 * 1024):
        # Boucle de 160 s au plus en WAV 32 kHz stéréo 16 bits : 20,5 Mo, sous le plafond des assets.
        super().__init__(url=url, transport=transport, timeout=timeout, max_bytes=max_bytes)

    async def generate(self, request, *, seed):
        request.check_lyrics()
        body = {"prompt": request.prompt(), "seed": seed, "bpm": request.bpm}
        if request.song:  # chanson (lot 5) : paroles validées, chantées dans leur langue, sans boucle
            body |= {"lyrics": request.song.lyrics, "vocal_language": request.song.lang}
            names = (("duration_s", "x-song-seconds"), ("start_s", "x-song-start"))
        else:
            names = (("duration_s", "x-loop-seconds"), ("start_s", "x-loop-start"), ("cut_s", "x-loop-cut"),
                     ("jump_db", "x-loop-jump-db"), ("similarity", "x-loop-similarity"))
        data, headers = await self.exchange("/music", body)
        try:
            measures = {key: float(headers[name]) for key, name in names}
            used = int(headers["x-music-seed"])
            if not all(math.isfinite(value) for value in measures.values()) or not 0 <= used < 2**31:
                raise ValueError
        except Exception:
            raise ProviderError("provider_invalid_response") from None
        if request.song:
            return MusicResult(data, "audio/wav", self.name, self.model, used, song=measures)
        return MusicResult(data, "audio/wav", self.name, self.model, used, measures)


class LocalAnimationProvider(LocalGpu, AnimationProvider):
    """Portrait qui parle (LivePortrait, MIT, banc du 26/12), pendant la durée d'une réplique ; WebM VP9 sans son.

    Le serveur décharge la voix ou l'image, puis anime le portrait dans un processus à part (comme la musique) d'après
    une vidéo de conduite livrée avec LivePortrait, à la durée demandée. Pas de repli : le portrait reste fixe."""
    name = "local-animation"
    model = "liveportrait"
    source = "LivePortrait (généré sur le PC de calcul local)"
    license = "MIT"

    async def generate(self, portrait, seconds):
        data = await self.post("/animate", {"image": base64.b64encode(portrait).decode(), "seconds": seconds})
        validate_video(data, "video/webm")
        return AnimationResult(data, "video/webm", self.name, self.model)


class LocalWallDetector(LocalGpu):
    """Segments bruts d'une image de carte (M-LSD, CDC Murs lot 2) ; rpg_media.core.wall_detection les trie ensuite.

    Pas de repli payant ni distant : PC éteint, le créateur dessine les murs ou réessaie plus tard."""
    name = "local-walls"
    model = "m-lsd-large-512"
    max_lines = 10_000  # M-LSD rend au plus 200 segments par tuile de 512 px, 25 tuiles pour 2 048 px

    async def state(self) -> str:
        """"ready", "busy" (le PC génère une voix ou une image), "outdated" (serveur sans /walls, à reconstruire) ou
        "unavailable" (pas de réponse)."""
        body = await self.health(5.0)
        if body is None:
            return "unavailable"
        if not isinstance(body.get("models"), dict) or "walls" not in body["models"]:
            return "outdated"
        return "busy" if body.get("busy") is True else "ready"

    async def lines(self, image: bytes) -> list[list[float]]:
        data = await self.post("/walls", {"image": base64.b64encode(image).decode()})
        try:
            lines = json.loads(data)["lines"]
            if not isinstance(lines, list) or len(lines) > self.max_lines:
                raise ValueError
            for line in lines:
                if (not isinstance(line, list) or len(line) != 4
                        or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in line)):
                    raise ValueError
        except Exception:
            raise ProviderError("provider_invalid_response") from None
        return lines


class LocalCutout(LocalGpu):
    """Jeton détouré d'un portrait confirmé (rembg, CDC identité des PNJ ID-12) : PNG avec transparence, même taille.

    Pas de repli payant ni distant : PC éteint, le portrait reste sans jeton ; le créateur relance ou envoie le sien."""
    name = "local-cutout"

    async def state(self) -> str:
        """"ready", "outdated" (serveur sans /cutout, à reconstruire) ou "unavailable" (pas de réponse). Le détourage
        tourne sur le processeur : une génération en cours sur la carte ne le retarde pas."""
        body = await self.health(5.0)
        if body is None:
            return "unavailable"
        if not isinstance(body.get("models"), dict) or "cutout" not in body["models"]:
            return "outdated"
        return "ready"

    async def model(self) -> str | None:
        body = await self.health(5.0)
        models = (body or {}).get("models")
        return models.get("cutout") if isinstance(models, dict) and isinstance(models.get("cutout"), str) else None

    async def cutout(self, image: bytes) -> bytes:
        return await self.post("/cutout", {"image": base64.b64encode(image).decode()})
