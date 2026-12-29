"""Models retained by the GTX 1080 benches, computed in fp32: fp16 is slow on Pascal and degraded the voices. Voice design
stays on Qwen3-TTS VoiceDesign (bench of 27/11/2026); lines are cloned by Fish Speech S1-mini with an emotion marker
(identity bench of 26/12/2026, chosen by ear on 28/12/2026). Images are FLUX.2 klein 4B fp8 in a ComfyUI process
(free portraits bench of 28/12/2026, chosen by Julien on 29/12/2026, `gpu_worker/flux.py`).

Only one voice or image model is resident: switching from voice to image (or design to clone) unloads the previous one
first. M-LSD (map walls, 6 MB) stays loaded beside it. Whisper large-v3-turbo int8 (1.2 GB, Whisper bench of 26/12/2026)
stays loaded beside the image model; the fp32 voice fills the card, so the voice and Whisper replace each other. Music (ACE-Step 1.5) runs in a separate process, after
everything here is unloaded (CDC Musique générée en local, lot 1, `gpu_worker/music.py`), and so does the animated
portrait (LivePortrait, CDC identité des PNJ ID-14, `gpu_worker/animate.py`).
"""
from __future__ import annotations

import gc
import io
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time

from .app import LoopNotFound

MODELS = {
    "design": os.environ.get("GPU_DESIGN_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"),
    # Fish Speech S1-mini (code Apache 2.0, poids CC-BY-NC-SA 4.0 : usage privé seulement), fp32 : il remplit la carte.
    "clone": "fishaudio/s1-mini",
    # Portraits et images (YVE-495) : FLUX.2 klein 4B distillé, poids fp8, dans un processus ComfyUI (gpu_worker/flux.py).
    "image": "black-forest-labs/FLUX.2-klein-4b-fp8",
    # M-LSD (détecteur de segments, Apache 2.0) : murs proposés sur une carte, CDC Murs lot 2.
    "walls": os.environ.get("GPU_WALLS_MODEL", "lllyasviel/Annotators/mlsd_large_512_fp32.pth"),
    # Jeton détouré d'un portrait confirmé (ID-12) : rembg, modèle IS-Net (Apache 2.0), sur le processeur.
    "cutout": os.environ.get("GPU_CUTOUT_MODEL", "isnet-general-use"),
    # Musique générée (MG-11, banc du 22/12) : ACE-Step 1.5 turbo (MIT), bf16 + délestage, dans un processus à part.
    "music": "ACE-Step/Ace-Step1.5",
    # Saisie vocale (SV-4, banc Whisper du 26/12) : faster-whisper large-v3-turbo int8, vocabulaire en initial_prompt.
    "transcription": os.environ.get("GPU_TRANSCRIPTION_MODEL", "large-v3-turbo"),
    # Portrait animé (ID-14, banc d'identité du 26/12) : LivePortrait (MIT), fp16, dans un processus à part.
    "animation": "KlingTeam/LivePortrait",
}
VOICE_KINDS = ("design", "clone")
FISH_REVISION = "f4b445029346701e082b60bb63fcc2d1bb17a0e2"  # même révision que le banc d'identité du 26/12
# Le dépôt des poids est « gated » : ils sont lus dans le cache du banc d'identité (monté en lecture seule par
# compose.gpu.yaml), sinon téléchargés avec HF_TOKEN dans le cache du serveur.
FISH_PATH = os.environ.get("GPU_FISH_PATH", "/bench-cache/identite/fish")
FISH_FILES = ("model.pth", "codec.pth", "config.json", "tokenizer.tiktoken", "special_tokens.json")
# Chargement du modèle de langue : 125 s au banc. Fish Speech attend son fil sans fin si le chargement échoue.
FISH_LOAD_TIMEOUT = float(os.environ.get("GPU_FISH_LOAD_TIMEOUT", "900"))
CACHE = "/cache"
# Marqueurs d'émotion de Fish Speech pour les répliques fétiches (CDC §4 : peur, colère, menace), ceux du banc.
EMOTION_MARKERS = {"fear": "(scared)", "anger": "(angry)", "threat": "(scornful)"}
SAMPLE_RATE = 16000
VOCABULARY_PROMPT = {"fr": "Partie de jeu de rôle. Noms propres : ", "en": "Role-playing game session. Proper names: "}
LOG = logging.getLogger("gpu_worker")
# Environnement Python de la musique (Python 3.12, ACE-Step 1.5) et délai d'un lot : chargement, 1 à 2 morceaux de 3 min.
MUSIC_PYTHON = os.environ.get("GPU_MUSIC_PYTHON", "/opt/music/bin/python")
MUSIC_TIMEOUT = float(os.environ.get("GPU_MUSIC_TIMEOUT", "1800"))
# Environnement Python de LivePortrait et délai d'une réplique : 12 s de calcul par seconde, 60 s de réplique au plus.
ANIMATION_PYTHON = os.environ.get("GPU_ANIMATION_PYTHON", "/opt/liveportrait-env/bin/python")
ANIMATION_TIMEOUT = float(os.environ.get("GPU_ANIMATION_TIMEOUT", "1500"))
SEED_RETRY = 1_000_003  # MG-8 : sans point de coupe, une autre graine avant de rendre loop_not_found
LANGUAGES = {"fr": "French", "en": "English"}
TILE, STRIDE = 512, 448  # M-LSD lit 512 px : la carte est lue par tuiles à sa résolution, qui se chevauchent


class GpuBackend:
    def __init__(self):
        self.kind, self.model = None, None
        self.walls_model = None  # M-LSD (6 Mo) reste chargé à côté du modèle de voix ou d'image : rien à recharger
        self.cutout_session = None  # rembg (180 Mo, processeur) : chargé au premier jeton, puis gardé
        self.whisper = None  # à côté du modèle d'images ; jamais avec la voix

    def models(self):
        return {**MODELS, "loaded": self.kind}

    def load_walls(self):
        if self.walls_model is None:
            import torch
            from controlnet_aux.mlsd.models.mbv2_mlsd_large import MobileV2_MLSD_Large
            from huggingface_hub import hf_hub_download

            repository, filename = MODELS["walls"].rsplit("/", 1)
            model = MobileV2_MLSD_Large()
            model.load_state_dict(torch.load(hf_hub_download(repository, filename), map_location="cpu"), strict=True)
            self.walls_model = model.to("cuda").eval()
        return self.walls_model

    def unload(self):
        """Rend la carte : la musique tourne dans un autre processus, qui a besoin de toute la VRAM libre."""
        self.unload_whisper()
        if self.model is None and self.walls_model is None:
            return
        self.walls_model = None
        self.drop_model()

    def drop_model(self):
        """Rend la VRAM du modèle de voix ou d'image. Fish Speech garde son modèle de langue dans un fil : l'arrêter
        d'abord, sinon ses poids restent sur la carte."""
        import torch

        if self.kind == "clone":
            self.model["queue"].put(None)
            self.model["thread"].join(timeout=30)
        elif self.kind == "image":
            self.model.stop()  # le processus ComfyUI rend la carte en s'arrêtant
        self.kind, self.model = None, None
        gc.collect()
        torch.cuda.empty_cache()

    def unload_whisper(self):
        if self.whisper is not None:
            # CTranslate2 garde ses poids tant qu'une référence vit : les libérer explicitement (banc du 26/12).
            self.whisper.model.unload_model()
            self.whisper = None
            gc.collect()

    def load_whisper(self):
        if self.whisper is None:
            if self.kind in VOICE_KINDS:  # permutation : la voix fp32 ne laisse pas la place (~2,4 s mesurées)
                self.drop_model()
            from faster_whisper import WhisperModel

            self.whisper = WhisperModel(MODELS["transcription"], device="cuda", compute_type="int8")
        return self.whisper

    def transcription_seconds(self):
        """Durée prévue d'une phrase selon la carte (banc du 26/12) : 1 s Whisper chargé, 3 s s'il faut le charger
        (permutation avec la voix : 2,4 s mesurées)."""
        return 1.0 if self.whisper is not None else 3.0

    def warm(self):
        """Au démarrage du serveur : le premier chargement (lecture du disque, 5 à 6 s) ne tombe pas sur une phrase."""
        self.load_whisper()

    def decode(self, audio):
        """Échantillons 16 kHz mono et durée en secondes, décodés en mémoire (PyAV), jamais écrits sur disque."""
        from faster_whisper.audio import decode_audio

        samples = decode_audio(io.BytesIO(audio), sampling_rate=SAMPLE_RATE)
        return samples, len(samples) / SAMPLE_RATE

    def transcribe(self, samples, lang, vocabulary):
        """Réglage retenu au banc : faisceau 5, sans le texte précédent ni horodatage, noms connus du joueur en invite."""
        model = self.load_whisper()
        options = {"initial_prompt": VOCABULARY_PROMPT[lang] + ", ".join(vocabulary) + "."} if vocabulary else {}
        segments, _ = model.transcribe(samples, language=lang, beam_size=5, condition_on_previous_text=False,
                                       without_timestamps=True, vad_filter=False, **options)
        return " ".join(segment.text.strip() for segment in segments).strip()  # le générateur fait le calcul

    def transcribe_segments(self, samples, lang, vocabulary):
        """Séance après coup (lot 5) : même modèle, avec l'horodatage de chaque phrase et le filtre de silence (un micro
        de séance se tait souvent). Rend [{"start": s, "text": …}] ; qui parle vient du micro, côté rpg-media."""
        model = self.load_whisper()
        options = {"initial_prompt": VOCABULARY_PROMPT[lang] + ", ".join(vocabulary) + "."} if vocabulary else {}
        segments, _ = model.transcribe(samples, language=lang, beam_size=5, condition_on_previous_text=False,
                                       vad_filter=True, **options)
        return [{"start": round(segment.start, 2), "text": segment.text.strip()} for segment in segments
                if segment.text.strip()]

    def load(self, kind):
        if self.kind == kind and (kind != "image" or self.model.alive()):
            return self.model
        import torch

        if kind in VOICE_KINDS:
            self.unload_whisper()
        self.drop_model()
        if kind == "image":
            from .flux import ComfyServer

            model = ComfyServer()
        elif kind == "clone":
            model = load_fish(torch.float32)
        else:
            from qwen_tts import Qwen3TTSModel

            model = Qwen3TTSModel.from_pretrained(MODELS[kind], device_map="cuda:0", dtype=torch.float32)
        self.kind, self.model = kind, model
        return model

    @staticmethod
    def seed(seed):
        import torch

        torch.manual_seed(seed)
        return torch.Generator(device="cpu").manual_seed(seed)

    @staticmethod
    def wav(samples, rate):
        import soundfile

        output = io.BytesIO()
        soundfile.write(output, samples, rate, format="WAV", subtype="PCM_16")
        return output.getvalue()

    def design(self, text, lang, description, seed):
        model = self.load("design")
        self.seed(seed)
        wavs, rate = model.generate_voice_design(text=text, language=LANGUAGES[lang], instruct=description)
        return self.wav(wavs[0], rate)

    def clone(self, text, lang, reference, reference_text, seed, emotion=None):
        """Réplique dite par la voix de référence ; Fish Speech reconnaît seul la langue du texte."""
        from fish_speech.utils.schema import ServeReferenceAudio, ServeTTSRequest

        model = self.load("clone")
        if emotion is not None:
            text = f"{EMOTION_MARKERS[emotion]} {text}"
        request = ServeTTSRequest(text=text, references=[ServeReferenceAudio(audio=reference, text=reference_text)],
                                  seed=seed, use_memory_cache="on", format="wav", normalize=False)
        final = None
        for result in model["tts"].inference(request):
            if result.code == "error":
                raise RuntimeError("fish speech failed")  # jamais le texte : il peut être « MJ seul »
            if result.code == "final":
                final = result.audio
        if final is None:
            raise RuntimeError("fish speech returned no audio")
        rate, samples = final
        return self.wav(samples, rate)

    def image(self, prompt, width, height, seed):
        """PNG à la taille demandée, dessiné directement (FLUX.2 klein vise le mégapixel), sans agrandissement."""
        return self.load("image").image(prompt, width, height, seed)

    def walls(self, picture):
        """Segments [x0, y0, x1, y1] en pixels de l'image (PNG, 2048 px de côté au plus, préparée par rpg-media)."""
        import numpy as np
        import torch
        from controlnet_aux.mlsd.utils import pred_lines
        from PIL import Image

        model = self.load_walls()
        pixels = np.array(Image.open(io.BytesIO(picture)).convert("RGB"))
        height, width = pixels.shape[:2]
        lines = []
        with torch.no_grad():
            for x, y in tiles(width, height):
                tile = np.ascontiguousarray(pixels[y:y + TILE, x:x + TILE])
                try:
                    found = pred_lines(tile, model, [TILE, TILE], 0.1, 10.0)
                except IndexError:  # aucun segment dans la tuile
                    continue
                lines.extend([float(a) + x, float(b) + y, float(c) + x, float(d) + y] for a, b, c, d in found)
        return lines

    def cutout(self, picture):
        """Portrait sans fond (PNG RGBA, même taille) ; sur le processeur, la carte reste au modèle de voix ou d'image."""
        from PIL import Image
        from rembg import new_session, remove

        if self.cutout_session is None:
            self.cutout_session = new_session(MODELS["cutout"], providers=["CPUExecutionProvider"])
        with Image.open(io.BytesIO(picture)) as source:
            result = remove(source.convert("RGB"), session=self.cutout_session)
        output = io.BytesIO()
        result.convert("RGBA").save(output, format="PNG")
        return output.getvalue()

    def music(self, prompt, bpm, seed, lyrics=None, vocal_language=None, *, command=None):
        """Boucle WAV sans coupure et ses mesures, après déchargement de la voix ou de l'image ; le processus de la
        musique se termine avec le morceau. Avec des paroles : une chanson, sans boucle (lot 5). `command` remplace la
        commande du processus en test."""
        self.unload()
        with tempfile.TemporaryDirectory() as out:
            job = {"prompt": prompt, "bpm": bpm, "seeds": [seed, (seed + SEED_RETRY) % 2**31], "out": out}
            if lyrics is not None:
                job |= {"lyrics": lyrics, "vocal_language": vocal_language}
            process = subprocess.run(command or [MUSIC_PYTHON, "-m", "gpu_worker.music"], input=json.dumps(job),
                                     capture_output=True, text=True, timeout=MUSIC_TIMEOUT,
                                     cwd=Path(__file__).resolve().parents[1])
            if process.returncode != 0:
                # Seulement le code et le nom de l'exception : la sortie d'ACE-Step peut citer le prompt, même
                # reformaté ou coupé (il peut venir d'une note « MJ seul »).
                LOG.error("music process failed (code %s, %s)", process.returncode, exception_name(process.stderr))
                raise RuntimeError("music process failed")
            result = json.loads((Path(out) / "result.json").read_text(encoding="utf-8"))
            if result.get("error") == "loop_not_found":
                raise LoopNotFound()
            return (Path(out) / "loop.wav").read_bytes(), result

    def animate(self, picture, seconds, *, command=None):
        """WebM du portrait qui parle pendant `seconds`, après déchargement de la voix ou de l'image ; le processus de
        LivePortrait se termine avec la vidéo. `command` remplace la commande du processus en test."""
        self.unload()
        with tempfile.TemporaryDirectory() as out:
            source = Path(out) / ("portrait.png" if picture.startswith(b"\x89PNG") else "portrait.jpg")
            source.write_bytes(picture)
            job = {"source": str(source), "seconds": seconds, "out": out}
            # Groupe de processus à part : au délai dépassé, LivePortrait et ffmpeg, lancés par animate.py, sont tués
            # avec lui ; sinon ils garderaient la carte pendant que le serveur charge le modèle suivant.
            process = subprocess.Popen(command or [ANIMATION_PYTHON, "-m", "gpu_worker.animate"], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                                       cwd=Path(__file__).resolve().parents[1])
            try:
                _, stderr = process.communicate(json.dumps(job), timeout=ANIMATION_TIMEOUT)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                LOG.error("animation process timed out")
                raise RuntimeError("animation process timed out") from None
            if process.returncode != 0:
                LOG.error("animation process failed (code %s, %s)", process.returncode, exception_name(stderr))
                raise RuntimeError("animation process failed")
            return (Path(out) / "animation.webm").read_bytes()


def fish_weights():
    """Dossier des poids de Fish Speech : celui du banc s'il est complet, sinon un téléchargement (HF_TOKEN requis)."""
    if all((Path(FISH_PATH) / name).is_file() for name in FISH_FILES):
        return FISH_PATH
    from huggingface_hub import snapshot_download

    return snapshot_download(MODELS["clone"], revision=FISH_REVISION, local_dir=str(Path(CACHE) / "fish"))


def load_fish(precision):
    """Modèle de langue (dans son propre fil, comme au banc), codec et moteur de Fish Speech, sans compilation."""
    from fish_speech.inference_engine import TTSInferenceEngine
    from fish_speech.models.dac.inference import load_model
    from fish_speech.models.text2semantic.inference import launch_thread_safe_queue
    from loguru import logger

    logger.disable("fish_speech")  # il journalise le texte de chaque réplique, qui peut être « MJ seul »
    path = fish_weights()
    before = set(threading.enumerate())
    launched = []
    # Lancé à part et surveillé : si le modèle ne se charge pas (mémoire pleine…), Fish Speech attendrait son fil sans
    # fin et la carte resterait prise, transcription comprise.
    launcher = threading.Thread(target=lambda: launched.append(launch_thread_safe_queue(
        checkpoint_path=path, device="cuda", precision=precision, compile=False)), daemon=True)
    launcher.start()
    deadline = time.monotonic() + FISH_LOAD_TIMEOUT
    while launcher.is_alive():
        launcher.join(0.5)
        # Fish Speech démarre son fil tout de suite : la demi-seconde passée, plus de fil vivant veut dire un échec.
        if launcher.is_alive() and (not worker_threads(before) or time.monotonic() > deadline):
            raise RuntimeError("fish speech language model did not load")
    if not launched:
        raise RuntimeError("fish speech language model did not load")
    queue = launched[0]
    # Le fil du modèle de langue (fonction `worker` de Fish Speech), à attendre quand on rend la carte.
    thread = next(iter(worker_threads(before)), None)
    try:
        decoder = load_model(config_name="modded_dac_vq", checkpoint_path=str(Path(path) / "codec.pth"), device="cuda")
        engine = TTSInferenceEngine(llama_queue=queue, decoder_model=decoder, precision=precision, compile=False)
    except BaseException:
        queue.put(None)  # sinon le modèle de langue resterait sur la carte, sans personne pour l'arrêter
        if thread is not None:
            thread.join(timeout=30)
        raise
    return {"tts": engine, "queue": queue, "thread": thread}


def worker_threads(before):
    return [t for t in threading.enumerate() if t not in before and t.name.endswith("(worker)")]


def exception_name(stderr):
    """Nom de la dernière exception d'une trace Python (`RuntimeError`, `torch.OutOfMemoryError`…), jamais son message."""
    for line in reversed(stderr.splitlines()):
        match = re.match(r"([A-Za-z_][\w.]*(?:Error|Exception|Interrupt|Exit))\b", line)
        if match:
            return match.group(1)
    return "unknown"


def tiles(width, height):
    """Coins des tuiles qui couvrent l'image ; la dernière de chaque rangée colle au bord."""
    def starts(size):
        if size <= TILE:
            return [0]
        return sorted({*range(0, size - TILE, STRIDE), size - TILE})
    return [(x, y) for y in starts(height) for x in starts(width)]


def app():
    """Entry point for uvicorn (`gpu_worker.backend:app`, factory)."""
    from .app import create_app

    return create_app(GpuBackend())
